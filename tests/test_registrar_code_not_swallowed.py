# -*- coding: utf-8 -*-
"""КОДЫ ПОДТВЕРЖДЕНИЯ СЪЕДАЛИСЬ CATCH-ALL ОБРАБОТЧИКОМ (боевой разбор 17.08).

Владелец несколько раз подряд не мог подключить свои рассылочные номера в
главном боте: вводил код — и НИЧЕГО не происходило. Так были потеряны
реальные попытки: код Telegram 59971, коды MAX 264763 и 656481. В логе от
этих сообщений оставалась одна строка «Update ... is handled. Duration 0 ms»
— обработчик ввода кода не вызывался вовсе.

Причина. В app/registrar/bot.py обработчик catch_pasted_token объявлен по
голому `F.text` (ловит ЛЮБОЙ текст) и стоит ВЫШЕ шагов MyAcc.phone/code/twofa.
Внутри стояла проверка «идёт диалог — не перехватываем» с обычным `return`.
Но в aiogram 3 `return` НЕ передаёт апдейт следующему обработчику: раз
фильтры сматчились, апдейт считается обработанным и обработка на этом
заканчивается. То есть «защита» не защищала — сообщение молча пропадало.
Пропустить апдейт дальше можно ТОЛЬКО через raise SkipHandler().

Тест гоняет НАСТОЯЩИЙ Dispatcher с настоящим роутером бота (feed_update), а не
имитацию: только так проверяется именно порядок/приоритет обработчиков, из-за
которого и возник баг.

Запуск: .venv/Scripts/python.exe tests/test_registrar_code_not_swallowed.py"""
import asyncio, os, sys, pathlib, datetime
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_codeswallow.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_codeswallow")
os.environ["ADMIN_TG_IDS"] = "777"
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_codeswallow.db"
if _dbf.exists():
    _dbf.unlink()

from aiogram import Dispatcher
from aiogram.types import Update, Message, Chat, User
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey

from app.db import init_db, dispose
import app.registrar.bot as rb

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


BOT_ID = 12345
USER_ID = 777          # совпадает с ADMIN_TG_IDS — иначе хендлеры молча выходят


class FakeBot:
    """Минимальный объект бота: Dispatcher требует .id для ключей FSM."""
    id = BOT_ID

    def __init__(self):
        self.sent = []

    async def __call__(self, method, *a, **kw):
        # aiogram зовёт бота для отправки ответов — просто запоминаем
        self.sent.append(method)
        return None


def make_message(text: str, msg_id: int = 1) -> Message:
    m = Message(
        message_id=msg_id,
        date=datetime.datetime.now(datetime.timezone.utc),
        chat=Chat(id=USER_ID, type="private"),
        from_user=User(id=USER_ID, is_bot=False, first_name="Владелец"),
        text=text,
    )
    return m


async def main():
    await init_db()

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(rb.router)
    bot = FakeBot()

    key = StorageKey(bot_id=BOT_ID, chat_id=USER_ID, user_id=USER_ID)
    state = FSMContext(storage=dp.storage, key=key)

    print("── 1. Код в состоянии MyAcc.code доходит до своего обработчика ──")
    # Перехватываем реальный обработчик кода: важно САМ ФАКТ вызова, а не то,
    # что он сделает дальше (там сеть, MAX/Telegram).
    called = {"code": None}
    orig_handler = rb.my_account_code

    async def spy_code_handler(msg, state, *a, **kw):
        called["code"] = (msg.text or "").strip()

    # Подменяем в уже зарегистрированном хендлере роутера — иначе декоратор
    # держит ссылку на исходную функцию и подмена модульного имени ничего не даст.
    patched = 0
    for h in rb.router.message.handlers:
        if getattr(h.callback, "__name__", "") == "my_account_code":
            h.callback = spy_code_handler
            patched += 1
    check("обработчик ввода кода найден в роутере и подменён шпионом", patched == 1)

    await state.set_state(rb.MyAcc.code)
    await state.update_data(account_id=1, platform="max")

    upd = Update(update_id=1, message=make_message("656481"))
    await dp.feed_update(bot, upd)

    check("код ДОШЁЛ до обработчика ввода кода, а не был съеден catch-all "
          "(боевой случай 17.08: коды 59971 / 264763 / 656481 терялись здесь)",
          called["code"] == "656481")

    print("\n── 2. Тот же путь для номера телефона (MyAcc.phone) ──")
    called_phone = {"text": None}

    async def spy_phone_handler(msg, state, *a, **kw):
        called_phone["text"] = (msg.text or "").strip()

    patched_phone = 0
    for h in rb.router.message.handlers:
        if getattr(h.callback, "__name__", "") == "my_account_phone":
            h.callback = spy_phone_handler
            patched_phone += 1
    check("обработчик ввода телефона найден", patched_phone == 1)

    await state.set_state(rb.MyAcc.phone)
    upd2 = Update(update_id=2, message=make_message("+79055535869"))
    await dp.feed_update(bot, upd2)
    check("номер телефона дошёл до своего обработчика", called_phone["text"] == "+79055535869")

    print("\n── 3. Облачный пароль (MyAcc.twofa) тоже не съедается ──")
    called_2fa = {"text": None}

    async def spy_2fa_handler(msg, state, *a, **kw):
        called_2fa["text"] = (msg.text or "").strip()

    for h in rb.router.message.handlers:
        if getattr(h.callback, "__name__", "") == "my_account_2fa":
            h.callback = spy_2fa_handler

    await state.set_state(rb.MyAcc.twofa)
    upd3 = Update(update_id=3, message=make_message("mysecret"))
    await dp.feed_update(bot, upd3)
    check("пароль 2FA дошёл до своего обработчика", called_2fa["text"] == "mysecret")

    print("\n── 4. Регресс: БЕЗ активного диалога catch-all работает как раньше ──")
    # Он обязан продолжать ловить свободный текст — это его прямая работа
    # (подсказка «Не понял команду» и приём вставленного токена).
    caught = {"text": None}
    orig_catch = None
    for h in rb.router.message.handlers:
        if getattr(h.callback, "__name__", "") == "catch_pasted_token":
            orig_catch = h.callback

            async def spy_catch(msg, state, *a, **kw):
                caught["text"] = (msg.text or "").strip()

            h.callback = spy_catch

    check("catch-all обработчик найден в роутере", orig_catch is not None)

    await state.clear()
    upd4 = Update(update_id=4, message=make_message("привет боту"))
    await dp.feed_update(bot, upd4)
    check("без диалога свободный текст по-прежнему попадает в catch-all "
          "(не сломали его полезную работу)", caught["text"] == "привет боту")

    print("\n── 5. Проверка самого механизма: SkipHandler, а не голый return ──")
    import inspect
    src = inspect.getsource(orig_catch)
    check("в коде используется raise SkipHandler() для проброса дальше",
          "SkipHandler" in src)
    check("голого `return` в ветке активного диалога больше нет",
          "is not None:\n        return" not in src)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
