# -*- coding: utf-8 -*-
"""Бесплатный пробный период: 5 дней, ОДИН на владельца (по tg_id), даёт активную
подписку plan=trial; после — только оплата. Запуск:
.venv/Scripts/python.exe tests/test_trial.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_trial.db'}"
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_trial.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


async def main():
    await init_db()
    OWNER_A, OWNER_B = 1001, 1002
    async with get_session() as s:
        t1 = await repo.create_tenant(s, owner_tg_id=OWNER_A, company_name="Первая")
        t2 = await repo.create_tenant(s, owner_tg_id=OWNER_A, company_name="Вторая")
        tb = await repo.create_tenant(s, owner_tg_id=OWNER_B, company_name="Чужая")
        t1id, t2id, tbid = t1.id, t2.id, tb.id

    async with get_session() as s:
        check("до триала подписка НЕ активна", not await repo.subscription_active(s, t1id))
        check("владелец A триал ещё не использовал", not await repo.owner_used_trial(s, OWNER_A))

    # ── выдаём триал первому кабинету владельца A ──
    async with get_session() as s:
        granted = await repo.grant_trial(s, t1id, OWNER_A)
    check("триал выдан (True)", granted is True)
    async with get_session() as s:
        check("после триала подписка АКТИВНА", await repo.subscription_active(s, t1id))
        left = await repo.trial_days_left(s, t1id)
        check(f"осталось ~5 дней (получено {left})", 4 <= left <= 5)
        check("владелец A помечен как использовавший триал", await repo.owner_used_trial(s, OWNER_A))

    # ── повторный триал тому же владельцу (второй кабинет) — ОТКАЗ ──
    async with get_session() as s:
        granted2 = await repo.grant_trial(s, t2id, OWNER_A)
    check("повторный триал владельцу A — отказ (False)", granted2 is False)
    async with get_session() as s:
        check("второй кабинет БЕЗ подписки (триал не выдан)", not await repo.subscription_active(s, t2id))

    # ── другой владелец получает свой триал ──
    async with get_session() as s:
        grantedB = await repo.grant_trial(s, tbid, OWNER_B)
    check("другой владелец B получил свой триал", grantedB is True)
    async with get_session() as s:
        check("кабинет B активен", await repo.subscription_active(s, tbid))

    # ── после оплаты plan становится бессрочным, trial_days_left=0 ──
    async with get_session() as s:
        await repo.activate_subscription(s, t1id, days=0)  # разовая покупка навсегда
    async with get_session() as s:
        check("после оплаты подписка активна (бессрочно)", await repo.subscription_active(s, t1id))
        check("trial_days_left=0 после перехода на платный", await repo.trial_days_left(s, t1id) == 0)
        check("оплаченный кабинет — lifetime", await repo.is_lifetime(s, t1id))

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
