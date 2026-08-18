# -*- coding: utf-8 -*-
"""Один пользователь может создавать НЕОГРАНИЧЕННОЕ число ботов рассылки
(несколько тенантов на одного владельца, каждый со своим ботом).
Запуск: .venv/Scripts/python.exe tests/test_multibot.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_multibot.db'}"
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_multibot.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session
from app import repo

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


async def main():
    await init_db()
    OWNER = 500

    # ── первая контора + бот ──
    async with get_session() as s:
        t1 = await repo.create_tenant(s, owner_tg_id=OWNER, company_name="Первая")
        await repo.set_client_bot(s, t1.id, "111:AAA", "first_bot")
        t1_id = t1.id
    async with get_session() as s:
        tenants = await repo.list_tenants_by_owner(s, OWNER)
        check("у владельца 1 контора", len(tenants) == 1)
        check("свежей конторы БЕЗ бота нет (все с ботом)",
              await repo.latest_botless_tenant(s, OWNER) is None)

    # ── вторая контора (создание ещё одного бота) ──
    async with get_session() as s:
        t2 = await repo.create_tenant(s, owner_tg_id=OWNER, company_name="Вторая")
        t2_id = t2.id
    async with get_session() as s:
        botless = await repo.latest_botless_tenant(s, OWNER)
        check("новая контора без бота найдена для привязки токена",
              botless is not None and botless.id == t2_id)
        tenants = await repo.list_tenants_by_owner(s, OWNER)
        check("у владельца теперь 2 конторы", len(tenants) == 2)

    # ── привязка бота ко ВТОРОЙ конторе ──
    async with get_session() as s:
        await repo.set_client_bot(s, t2_id, "222:BBB", "second_bot")
    async with get_session() as s:
        with_bots = [t for t in await repo.list_tenants_by_owner(s, OWNER)
                     if t.client_bot_username]
        names = sorted(t.client_bot_username for t in with_bots)
        check("оба бота у одного владельца", names == ["first_bot", "second_bot"])
        check("после привязки свежей конторы без бота снова нет",
              await repo.latest_botless_tenant(s, OWNER) is None)

    # ── третья и четвёртая — предела нет ──
    async with get_session() as s:
        for i in range(3, 6):
            t = await repo.create_tenant(s, owner_tg_id=OWNER, company_name=f"Контора{i}")
            await repo.set_client_bot(s, t.id, f"{i}00:CCC", f"bot{i}")
    async with get_session() as s:
        tenants = await repo.list_tenants_by_owner(s, OWNER)
        check("владелец держит 5 ботов рассылки (лимита нет)", len(tenants) == 5)

    # ── боты у РАЗНЫХ владельцев не смешиваются ──
    async with get_session() as s:
        other = await repo.create_tenant(s, owner_tg_id=999, company_name="Чужая")
        await repo.set_client_bot(s, other.id, "999:ZZZ", "other_bot")
    async with get_session() as s:
        mine = await repo.list_tenants_by_owner(s, OWNER)
        theirs = await repo.list_tenants_by_owner(s, 999)
        check("свои боты у владельца — 5", len(mine) == 5)
        check("чужой владелец видит только свой 1", len(theirs) == 1)
        check("latest_botless чужого не задевает мои",
              await repo.latest_botless_tenant(s, OWNER) is None)

    # ── каждый бот — независимая контора (свои аккаунты) ──
    from app.models import Platform
    async with get_session() as s:
        a1 = await repo.add_account(s, t1_id, Platform.whatsapp, "+70000000001")
        a2 = await repo.add_account(s, t2_id, Platform.whatsapp, "+70000000002")
    async with get_session() as s:
        acc1 = await repo.list_accounts(s, t1_id)
        acc2 = await repo.list_accounts(s, t2_id)
        check("аккаунты не пересекаются между ботами одного владельца",
              len(acc1) == 1 and len(acc2) == 1 and acc1[0].id != acc2[0].id)

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
