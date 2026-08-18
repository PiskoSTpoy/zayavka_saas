# -*- coding: utf-8 -*-
"""Реферальная программа: приглашение → оплата → начисление 30%.
Запуск: .venv/Scripts/python.exe tests/test_referral.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_ref.db'}"
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_ref.db"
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
    REFERRER_TG, NEWBIE_TG, SELF_TG = 100, 200, 300

    # реферер уже с конторой
    async with get_session() as s:
        ref = await repo.create_tenant(s, owner_tg_id=REFERRER_TG, company_name="Партнёр")
        ref_id = ref.id

    # ── новичок приходит по реф-ссылке ДО создания своей конторы ──
    async with get_session() as s:
        added = await repo.set_pending_referral(s, NEWBIE_TG, ref_id)
        check("отложенный реферал записан", added)

    # ── самоприглашение запрещено ──
    async with get_session() as s:
        selfref = await repo.set_pending_referral(s, REFERRER_TG, ref_id)
        check("сам себя пригласить нельзя", selfref is False)

    # ── новичок создаёт контору → реферер привязывается ──
    async with get_session() as s:
        nt = await repo.create_tenant(s, owner_tg_id=NEWBIE_TG, company_name="Новичок")
        newbie_id = nt.id
        await repo.apply_pending_referral(s, newbie_id, NEWBIE_TG)
    async with get_session() as s:
        nt = await repo.get_tenant(s, newbie_id)
        check("контора новичка привязана к рефереру", nt.referred_by_tenant_id == ref_id)
        # отложенная запись удалена
        from app.models import PendingReferral
        pr = await s.get(PendingReferral, NEWBIE_TG)
        check("отложенная запись убрана после применения", pr is None)

    # ── оплата новичка → 30% рефереру ──
    async with get_session() as s:
        earned = await repo.accrue_referral(s, newbie_id, "pay_1", 13900)
    check("начислено 30% от 13900 = 4170", earned == 4170)

    # ── идемпотентность: тот же платёж не начисляет дважды ──
    async with get_session() as s:
        again = await repo.accrue_referral(s, newbie_id, "pay_1", 13900)
    check("повторный тот же платёж НЕ начисляет", again is None)

    # ── второй платёж (продление) → ещё начисление ──
    async with get_session() as s:
        e2 = await repo.accrue_referral(s, newbie_id, "pay_2", 13900)
    check("второй платёж начисляет снова", e2 == 4170)

    # ── статистика реферера ──
    async with get_session() as s:
        st = await repo.referral_stats(s, ref_id)
    check("приглашён 1", st["referred_count"] == 1)
    check("оплат учтено 2", st["paid_conversions"] == 2)
    check("всего начислено 8340", st["total_rub"] == 8340)
    check("к выплате 8340 (пока не выплачено)", st["unpaid_rub"] == 8340)

    # ── клиент без реферера — начисления нет ──
    async with get_session() as s:
        solo = await repo.create_tenant(s, owner_tg_id=999, company_name="Сам пришёл")
        none_earn = await repo.accrue_referral(s, solo.id, "pay_solo", 13900)
    check("без реферера начисления нет", none_earn is None)

    # ── админский список выплат ──
    async with get_session() as s:
        payouts = await repo.all_referral_earnings(s, only_unpaid=True)
    check("в списке выплат 2 начисления", len(payouts) == 2)

    # ── новичок с УЖЕ существующей конторой реф-ссылку игнорирует ──
    async with get_session() as s:
        late = await repo.set_pending_referral(s, NEWBIE_TG, ref_id)
    check("у существующего клиента реф не переписывается", late is False)

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
