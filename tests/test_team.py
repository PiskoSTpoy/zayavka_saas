# -*- coding: utf-8 -*-
"""Команда кабинета (несколько пользователей на одну оплату) + бессрочный доступ.
Запуск: .venv/Scripts/python.exe tests/test_team.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_team.db'}"
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_team.db"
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
    OWNER, EMP1, EMP2, STRANGER = 1001, 2002, 3003, 9009

    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=OWNER, company_name="Аркона")
        tid = t.id

    # ── бессрочная подписка ──
    async with get_session() as s:
        await repo.activate_subscription(s, tid, days=0)  # 0 = навсегда
    async with get_session() as s:
        check("бессрочный доступ = активен", await repo.subscription_active(s, tid))
        check("is_lifetime распознаёт бессрочный", await repo.is_lifetime(s, tid))

    # продление на 30 дней — НЕ бессрочный
    async with get_session() as s:
        t2 = await repo.create_tenant(s, owner_tg_id=5005, company_name="Другая")
        tid2 = t2.id
        await repo.activate_subscription(s, tid2, days=30)
    async with get_session() as s:
        check("30-дневная активна", await repo.subscription_active(s, tid2))
        check("30-дневная НЕ бессрочная", not await repo.is_lifetime(s, tid2))

    # ── команда: владелец + сотрудники ──
    async with get_session() as s:
        await repo.ensure_owner_member(s, tid, OWNER, display_name="Босс")
    async with get_session() as s:
        check("владелец в команде как owner",
              await repo.is_team_member(s, tid, OWNER))
        members = await repo.list_members(s, tid)
        check("в команде 1 (владелец)", len(members) == 1 and members[0].role == "owner")

    # ── приглашение сотрудника ──
    async with get_session() as s:
        token = await repo.create_team_invite(s, tid, OWNER)
    check("токен приглашения выдан", bool(token) and token.startswith("t"))

    async with get_session() as s:
        got = await repo.consume_team_invite(s, token, EMP1)
        check("инвайт ведёт в правильный кабинет", got == tid)
        await repo.add_member(s, tid, EMP1, display_name="Иван")
    async with get_session() as s:
        check("сотрудник получил доступ", await repo.is_team_member(s, tid, EMP1))
        check("сотрудник НЕ владелец", not (await _role(s, tid, EMP1)) == "owner")

    # ── ссылка ПОСТОЯННАЯ (просьба 04.08 — раньше была одноразовой): тот же
    #    токен пускает и ВТОРОГО, РАЗНОГО человека ──
    async with get_session() as s:
        again = await repo.consume_team_invite(s, token, EMP2)
        check("та же ссылка второй раз ведёт в тот же кабинет (не одноразовая)",
              again == tid)
        await repo.add_member(s, tid, EMP2, display_name="Пётр")
    async with get_session() as s:
        check("второй сотрудник тоже получил доступ по той же ссылке",
              await repo.is_team_member(s, tid, EMP2))

    # ── find_tenant_for_user: сотрудник находит свой кабинет ──
    async with get_session() as s:
        ft = await repo.find_tenant_for_user(s, EMP1)
        check("сотрудник находит кабинет по членству", ft is not None and ft.id == tid)
        fo = await repo.find_tenant_for_user(s, OWNER)
        check("владелец тоже находится через членство", fo is not None and fo.id == tid)
        fn = await repo.find_tenant_for_user(s, STRANGER)
        check("посторонний кабинета не имеет", fn is None)

    # ── удаление сотрудника ──
    async with get_session() as s:
        removed = await repo.remove_member(s, tid, EMP1)
        check("сотрудник удалён", removed)
    async with get_session() as s:
        check("после удаления доступа нет", not await repo.is_team_member(s, tid, EMP1))

    # ── владельца удалить НЕЛЬЗЯ ──
    async with get_session() as s:
        cant = await repo.remove_member(s, tid, OWNER)
        check("владельца удалить нельзя", not cant)
    async with get_session() as s:
        check("владелец всё ещё в команде", await repo.is_team_member(s, tid, OWNER))

    # ── отзыв неиспользованного приглашения ──
    async with get_session() as s:
        tok2 = await repo.create_team_invite(s, tid, OWNER)
        revoked = await repo.revoke_team_invite(s, tok2, tid)
        check("неиспользованный инвайт отозван", revoked)
    async with get_session() as s:
        dead = await repo.consume_team_invite(s, tok2, EMP2)
        check("отозванный инвайт не срабатывает", dead is None)

    # ── инвайт нельзя применить к ЧУЖОМУ кабинету (защита от подмены) ──
    async with get_session() as s:
        tok3 = await repo.create_team_invite(s, tid, OWNER)
    async with get_session() as s:
        # consume вернёт tid (не tid2); обработчик /start сверяет с текущим кабинетом
        val = await repo.consume_team_invite(s, tok3, EMP2)
        check("инвайт несёт tenant_id своего кабинета", val == tid)

    # ── повторное добавление того же — идемпотентно, без дублей ──
    async with get_session() as s:
        await repo.add_member(s, tid, EMP2, display_name="Пётр")
        first = await repo.add_member(s, tid, EMP2, display_name="Пётр")
        check("повторный add_member не плодит дубль", first is False)
        members = await repo.list_members(s, tid)
        emp2_rows = [m for m in members if m.tg_id == EMP2]
        check("сотрудник в списке ровно один раз", len(emp2_rows) == 1)

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


async def _role(s, tid, tg_id):
    from app.models import TenantMember
    from sqlalchemy import select
    r = await s.execute(select(TenantMember).where(
        TenantMember.tenant_id == tid, TenantMember.tg_id == tg_id))
    row = r.scalar_one_or_none()
    return row.role if row else None


if __name__ == "__main__":
    asyncio.run(main())
