# -*- coding: utf-8 -*-
"""КОНТОРА БЕЗ СВОЕГО БОТА НЕ ДОЛЖНА БЫТЬ НЕМОЙ.

Движок пишет людям через sender, который регистрирует КАБИНЕТ-БОТ конторы при
старте (runner.py:97 → ENGINE.register_dm). У конторы, живущей в едином боте,
своего бота нет — она бы никогда не попала в _dm_senders, и _dm вернул бы False
БЕЗ ЕДИНОЙ ЗАПИСИ В ЛОГ (manager.py: `if not sender or not tg_id: return False`).

Через эту воронку идёт всё человеческое: отчёты о доставке заявки, «MAX-аккаунт
отвалился, нужен повторный вход», «подписка кончилась», «заявка не ушла, группы
отвалились». То есть контора молча перестала бы получать вообще всё.

Сторожим две вещи: запасной канал работает, и он НЕ перебивает легаси-кабинет
(иначе человек получал бы одну переписку в двух разных ботах).

Запуск: .venv/Scripts/python.exe tests/test_uni_engine_dm.py"""
import asyncio
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_unidm.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_unidm")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_dbf = ROOT / "data" / "test_unidm.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


LEGACY_OWNER = 501     # контора со своим кабинет-ботом
UNI_OWNER = 502        # контора живёт в едином боте


class FakeBot:
    def __init__(s, name):
        s.name = name
        s.msgs = []
        s.docs = []

    async def send_message(s, chat_id, text, **k):
        s.msgs.append((chat_id, text))

    async def send_document(s, chat_id, doc, caption="", reply_markup=None, **k):
        s.docs.append((chat_id, caption))


async def main():
    await init_db()
    from app.engine.manager import ENGINE
    from app.tenant.runner import RUNNER

    async with get_session() as s:
        leg = await repo.create_tenant(s, owner_tg_id=LEGACY_OWNER, company_name="Легаси")
        uni = await repo.create_tenant(s, owner_tg_id=UNI_OWNER, company_name="Единая")
        leg_id, uni_id = leg.id, uni.id

    print("── 1. До подключения единого бота — как было ──")
    got = await ENGINE._dm_owner(uni_id, "проверка")
    check("контора без своего бота НЕ получает ничего", got is False)

    print("\n── 2. Подключили единый бот ──")
    uni_bot = FakeBot("uni")
    RUNNER.attach_uni_bot(uni_bot)
    got = await ENGINE._dm_owner(uni_id, "аккаунт отвалился")
    check("теперь сообщение доставлено", got is True)
    check("и пришло ВЛАДЕЛЬЦУ этой конторы",
          uni_bot.msgs and uni_bot.msgs[-1][0] == UNI_OWNER)
    check("с тем же текстом", uni_bot.msgs and "аккаунт отвалился" in uni_bot.msgs[-1][1])

    print("\n── 3. Легаси-кабинет перекрывает единый ──")
    # Иначе владелец легаси-конторы получал бы одну переписку в двух ботах.
    legacy_sent = []

    async def legacy_sender(tg_id, text):
        legacy_sent.append((tg_id, text))

    ENGINE.register_dm(leg_id, legacy_sender)
    before_uni = len(uni_bot.msgs)
    got = await ENGINE._dm_owner(leg_id, "сводка за день")
    check("сообщение доставлено", got is True)
    check("ушло СВОИМ ботом конторы", legacy_sent and legacy_sent[-1][0] == LEGACY_OWNER)
    check("а единый бот не дублировал", len(uni_bot.msgs) == before_uni)

    print("\n── 4. Отписали кабинет — подхватывает единый ──")
    ENGINE.unregister_dm(leg_id)
    got = await ENGINE._dm_owner(leg_id, "после переезда")
    check("контора не онемела", got is True)
    check("теперь пишет единый бот",
          uni_bot.msgs and uni_bot.msgs[-1][1] == "после переезда")

    print("\n── 5. Отчёты раннера тоже находят бота ──")
    # send_to_tenant_owner/send_document_to_owner раньше искали ТОЛЬКО свой
    # кабинет-бот: суточная сводка заявок и выгрузка контактов для конторы без
    # бота проваливались молча.
    sent = await RUNNER.send_to_tenant_owner(uni_id, "суточная сводка")
    check("send_to_tenant_owner работает без кабинет-бота", sent is True)
    check("сводка ушла владельцу", uni_bot.msgs[-1] == (UNI_OWNER, "суточная сводка"))
    sent_doc = await RUNNER.send_document_to_owner(uni_id, b"data", "f.xlsx", "выгрузка")
    check("send_document_to_owner тоже", sent_doc is True)
    check("файл ушёл владельцу", uni_bot.docs and uni_bot.docs[-1][0] == UNI_OWNER)

    print("\n── 6. Единый бот не поднят — поведение прежнее ──")
    RUNNER._uni_bot = None
    ENGINE._uni_sender = None
    async with get_session() as s:
        solo = await repo.create_tenant(s, owner_tg_id=777, company_name="Одинокая")
        solo_id = solo.id
    check("без единого бота контора без кабинета снова молчит",
          await ENGINE._dm_owner(solo_id, "x") is False)
    check("и раннер тоже отказывает",
          await RUNNER.send_to_tenant_owner(solo_id, "x") is False)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
