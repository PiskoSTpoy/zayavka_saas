# -*- coding: utf-8 -*-
"""КНОПКА «🏠 Меню»: возврат в главное меню без ручного набора /start.

Просьба 12.08 (со скриншотом): чтобы вернуться в начало, приходилось вспоминать и
набирать команду /start — кнопку в интерфейсе просили именно ради этого.

Главный риск правки — не в самой кнопке, а в том, что бот принимает СВОБОДНЫЙ ТЕКСТ
как заявку. Если нажатие не перехватить раньше приёмника текста, «🏠 Меню» уедет в
рассылку по чатам спецтехники или получит ответ «как отправить заявку». Поэтому
обработчик стоит выше по файлу — тест это и стережёт.

Что проверяем:
  • нажатие открывает главное меню;
  • оно работает и посреди недоделанного диалога, сбрасывая его (иначе человек
    застревает ровно там, откуда просил выход);
  • обработчик зарегистрирован РАНЬШЕ приёмника свободного текста;
  • сам приёмник заявок при этом цел и на «🏠 Меню» не срабатывает;
  • /start ставит клавиатуру, и она постоянная (Telegram иначе её прячет);
  • подключение номера не оставляет человека без кнопки.

Запуск: .venv/Scripts/python.exe tests/test_home_button.py"""
import asyncio
import inspect
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_home.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_home")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_home.db"
if _dbf.exists():
    _dbf.unlink()

from aiogram.types import ReplyKeyboardMarkup, InlineKeyboardMarkup
from app.db import init_db, get_session, dispose
from app import repo
from app.tenant import client_bot as CB

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


class FakeState:
    def __init__(self, st=None): self.st = st
    async def clear(self): self.st = None
    async def get_state(self): return self.st
    async def get_data(self): return {}


class FakeUser:
    def __init__(self, uid): self.id = uid; self.first_name = "Тест"; self.last_name = ""


class FakeMsg:
    def __init__(self, uid=100, text=""):
        self.from_user = FakeUser(uid); self.text = text
        self.answers = []
    async def answer(self, text, reply_markup=None, **kw):
        self.answers.append((text, reply_markup)); return self


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=100, company_name="Кнопка")
        tid = t.id

    print("── 1. Нажатие открывает главное меню ──")
    m = FakeMsg(text=CB.HOME_BUTTON)
    st = FakeState()
    await CB.home_button(m, st, tid, is_owner=True)
    check("бот ответил", len(m.answers) == 1)
    txt, kb = m.answers[0]
    check("это главное меню", "Главное меню" in txt)
    check("с меню кнопок", isinstance(kb, InlineKeyboardMarkup))
    check("меню не пустое", len(kb.inline_keyboard) > 0)

    print("\n── 2. Работает посреди диалога и сбрасывает его ──")
    m2 = FakeMsg(text=CB.HOME_BUTTON)
    st2 = FakeState(st="Connect:phone")     # человек застрял на вводе номера
    await CB.home_button(m2, st2, tid, is_owner=True)
    check("диалог сброшен", await st2.get_state() is None)
    check("меню показано", "Главное меню" in m2.answers[0][0])

    print("\n── 3. Нажатие НЕ уедет в рассылку как заявка ──")
    src = inspect.getsource(CB)
    pos_home = src.find('@router.message(F.text == HOME_BUTTON)')
    pos_any = src.find('@router.message(F.text)\nasync def any_text_request')
    check("обработчик кнопки найден", pos_home > 0)
    check("приёмник свободного текста найден", pos_any > 0)
    check("кнопка перехватывается РАНЬШЕ приёмника текста", pos_home < pos_any)
    # приёмник заявок цел: тег по-прежнему распознаётся, а надпись кнопки — нет
    from app.engine import routing
    check("«#заявка …» остаётся заявкой",
          any(routing.classify_all("#заявка Кран 25т, Химки").values()))
    check("надпись кнопки заявкой не считается",
          not any(routing.classify_all(CB.HOME_BUTTON).values()))

    print("\n── 4. Клавиатура постоянная ──")
    kb = CB._home_kb()
    check("это клавиатура под полем ввода", isinstance(kb, ReplyKeyboardMarkup))
    check("на ней одна кнопка", len(kb.keyboard) == 1 and len(kb.keyboard[0]) == 1)
    check("подпись совпадает с фильтром", kb.keyboard[0][0].text == CB.HOME_BUTTON)
    check("Telegram её не спрячет", kb.is_persistent is True)
    check("подгоняется по размеру", kb.resize_keyboard is True)

    print("\n── 5. /start ставит кнопку ──")
    m3 = FakeMsg()
    await CB._ensure_home_button(m3)
    check("сообщение с клавиатурой ушло", len(m3.answers) == 1)
    check("в нём именно постоянная клавиатура",
          isinstance(m3.answers[0][1], ReplyKeyboardMarkup))

    print("\n── 6. Подключение номера не оставляет без кнопки ──")
    src_connect = src[src.find("Принял номер, подключаю"):][:200]
    check("клавиатура не удаляется наглухо", "ReplyKeyboardRemove" not in src_connect)
    check("вместо этого возвращается «Меню»", "_home_kb()" in src_connect)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
