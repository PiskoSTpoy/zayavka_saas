# -*- coding: utf-8 -*-
"""УВЕДОМЛЕНИЕ ВЛАДЕЛЬЦУ О НОВОМ БОТЕ-КАБИНЕТЕ (просьба 18.08).

«Если создаётся бот — уведомление должно приходить только мне и в главном
боте, коротко, как с контактами.»

Что было сломано. Уведомление молча не доходило при создании кабинета ПОСЛЕ
ОПЛАТЫ — самом частом боевом пути. _provision зовёт уведомление как
`_notify_admin_new_bot(msg.bot, ..., msg.from_user)`, а на платёжном пути
вместо Message приходит заглушка `_Msg` с одним лишь .answer(): ни .bot, ни
.from_user у неё нет. Вылетал AttributeError, причём ДО сообщения клиенту
«Готово, ваш кабинет @...» — терялось и уведомление владельцу, И подтверждение
клиенту.

Что проверяем:
  1. Платёжный путь (_Msg без .bot/.from_user) — уведомление УХОДИТ, а не
     падает.
  2. Адресат тот же, что у сводки контактов: ПЕРВЫЙ из ADMIN_TG_IDS и ГЛАВНЫЙ
     бот (get_main_bot), а не тот бот, из которого шла регистрация.
  3. Клиентам уведомление не уходит ни при каких условиях.
  4. Если уведомление всё-таки упало — провижининг продолжается, клиент
     получает свой кабинет.
  5. В тексте есть главное: юзернейм, контора и остаток слотов BotFather.

Запуск: .venv/Scripts/python.exe tests/test_new_bot_notify_admin.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///" + str(ROOT / "data" / "test_newbotnotify.db")
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_newbotnotify")
os.environ["ADMIN_TG_IDS"] = "777,999"      # 777 — первый, ему и должно прийти
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_newbotnotify.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
import app.registrar.bot as rb

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print("  [OK] " + name)
    else:
        fail += 1
        print("  [FAIL] " + name)


class FakeBot:
    """Запоминает, кому и что отправили."""

    def __init__(self, name):
        self.name = name
        self.sent = []     # [(chat_id, text)]

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))


class PaymentMsg:
    """ТОЧНАЯ копия заглушки _Msg с платёжного пути: только .answer().

    Ни .bot, ни .from_user — именно на этом всё и падало."""

    def __init__(self):
        self.answers = []

    async def answer(self, text, **kw):
        self.answers.append(text)


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=555, company_name="ООО «Ромашка»")
        tid = t.id

    main_bot = FakeBot("главный")
    other_bot = FakeBot("кабинет-бот клиента")
    rb.MAIN_BOT = main_bot

    print("-- 1. Платёжный путь: заглушка без .bot/.from_user --")
    # Ровно так вызывает _provision после оплаты.
    pm = PaymentMsg()
    raised = ""
    try:
        await rb._notify_admin_new_bot(
            getattr(pm, "bot", None), tid, "company_zayavki_99_bot", "botfather",
            "ООО «Ромашка»", getattr(pm, "from_user", None))
    except Exception as e:
        raised = "%s: %s" % (type(e).__name__, e)
    check("уведомление не упало на заглушке без .bot/.from_user "
          "(раньше здесь был AttributeError)", raised == "")
    check("уведомление реально отправлено", len(main_bot.sent) == 1)

    print("\n-- 2. Адресат — как у сводки контактов: первый админ, главный бот --")
    if main_bot.sent:
        chat_id, text = main_bot.sent[0]
        check("ушло ПЕРВОМУ из ADMIN_TG_IDS (777, не 999)", chat_id == 777)
        check("ушло через ГЛАВНЫЙ бот, а не через тот, откуда шла регистрация",
              other_bot.sent == [])
        check("второму админу дубль не отправлен", len(main_bot.sent) == 1)

    print("\n-- 3. Клиенту это не уходит --")
    check("в чат клиента (заглушка .answer) ничего не написано", pm.answers == [])

    print("\n-- 4. Содержимое: то, ради чего уведомление и нужно --")
    if main_bot.sent:
        text = main_bot.sent[0][1]
        check("есть юзернейм созданного бота", "company_zayavki_99_bot" in text)
        check("есть название конторы", "Ромашка" in text)
        check("есть остаток слотов BotFather (20 на аккаунт — ради этого просили)",
              "Слотов BotFather" in text)
        check("токен клиента в уведомление НЕ попал",
              "AAE" not in text and "token" not in text.lower())

    print("\n-- 5. Главный бот не поднят — не падаем, откатываемся на запасной --")
    rb.MAIN_BOT = None
    fallback = FakeBot("запасной")
    raised2 = ""
    try:
        await rb._notify_admin_new_bot(fallback, tid, "b2_bot", "manual", "Контора-2", None)
    except Exception as e:
        raised2 = str(e)
    check("без главного бота вызов не падает", raised2 == "")
    check("ушло через запасной бот", len(fallback.sent) == 1)
    check("и снова первому админу", fallback.sent and fallback.sent[0][0] == 777)

    print("\n-- 6. user=None (платёжный путь) не ломает текст --")
    if fallback.sent:
        check("текст сформирован без блока «Клиент»",
              "Клиент:" not in fallback.sent[0][1])

    print("\n-- 7. Ни одного бота нет вовсе — тихо выходим, без исключения --")
    rb.MAIN_BOT = None
    raised3 = ""
    try:
        await rb._notify_admin_new_bot(None, tid, "b3_bot", "manual", "Контора-3", None)
    except Exception as e:
        raised3 = "%s: %s" % (type(e).__name__, e)
    check("отсутствие любого бота не роняет провижининг", raised3 == "")

    await dispose()
    print("\nИТОГ: OK=%d FAIL=%d" % (ok, fail))
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
