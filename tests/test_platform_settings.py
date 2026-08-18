# -*- coding: utf-8 -*-
"""Динамические настройки платформы (просьба 05.08): один админ должен уметь
из панели @zayavki_spectech_reg_bot включать «весь сервис временно бесплатный»
и менять срок пробного периода — БЕЗ правки кода, и эти настройки общие на ВСЕ
боты платформы (registrar + marketplace + будущие), т.к. хранятся в едином
AppSetting, а не привязаны к конкретному tenant_id.

Проверяем:
  1. is_platform_free/set_platform_free — рубильник, по умолчанию выключен.
  2. get_trial_days/set_trial_days — настраиваемый срок, по умолчанию TRIAL_DAYS.
  3. grant_trial(days=None) реально берёт ТЕКУЩУЮ настройку, а не хардкод —
     иначе смена /trial_days N не применялась бы к новым триалам.
  4. free-режим НЕ мешает уже выданным подпискам/триалам — это переключатель
     для НОВЫХ подключений, а не глобальная подмена subscription_active.

Запуск: .venv/Scripts/python.exe tests/test_platform_settings.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_platform_settings.db'}"
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_platform_settings.db"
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

    # ============ 1) рубильник free-mode: по умолчанию выключен, переключается ==
    async with get_session() as s:
        check("по умолчанию сервис НЕ бесплатный", not await repo.is_platform_free(s))
        await repo.set_platform_free(s, True)
    async with get_session() as s:
        check("после set_platform_free(True) — включено", await repo.is_platform_free(s))
    async with get_session() as s:
        await repo.set_platform_free(s, False)
    async with get_session() as s:
        check("после set_platform_free(False) — снова выключено",
              not await repo.is_platform_free(s))

    # ============ 2) срок триала: по умолчанию TRIAL_DAYS, настраивается =========
    async with get_session() as s:
        check(f"по умолчанию срок триала = TRIAL_DAYS ({repo.TRIAL_DAYS})",
              await repo.get_trial_days(s) == repo.TRIAL_DAYS)
        await repo.set_trial_days(s, 14)
    async with get_session() as s:
        check("после /trial_days 14 — get_trial_days отдаёт 14",
              await repo.get_trial_days(s) == 14)

    # set_trial_days защищается от мусора (0/отрицательное) — не роняет триалы в 0
    async with get_session() as s:
        await repo.set_trial_days(s, 0)
    async with get_session() as s:
        check("set_trial_days(0) не превращает срок в 0 (минимум 1)",
              await repo.get_trial_days(s) >= 1)

    async with get_session() as s:
        await repo.set_trial_days(s, 7)

    # ============ 3) grant_trial(days=None) реально берёт ТЕКУЩУЮ настройку =======
    OWNER_C = 2001
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=OWNER_C, company_name="Настройка триала")
        tid = t.id
    async with get_session() as s:
        granted = await repo.grant_trial(s, tid, OWNER_C)  # days НЕ передан
    check("триал выдан без явного days", granted is True)
    async with get_session() as s:
        left = await repo.trial_days_left(s, tid)
        check(f"выдано РОВНО 7 дней (текущая настройка), получено {left}", 6 <= left <= 7)

    # смена настройки НЕ трогает уже выданный триал (только будущие)
    async with get_session() as s:
        await repo.set_trial_days(s, 20)
    async with get_session() as s:
        left2 = await repo.trial_days_left(s, tid)
        check("уже выданный триал не изменился задним числом (не 20)", left2 <= 7)

    # ============ 4) free-mode не подменяет subscription_active для СУЩЕСТВУЮЩИХ =
    OWNER_D = 2002
    async with get_session() as s:
        t2 = await repo.create_tenant(s, owner_tg_id=OWNER_D, company_name="Без подписки")
        tid2 = t2.id
        await repo.set_platform_free(s, True)
    async with get_session() as s:
        check("free-mode включён, но БЕЗ activate_subscription подписка НЕ активна "
              "(рубильник управляет UX онбординга, а не проверкой доступа)",
              not await repo.subscription_active(s, tid2))
        await repo.set_platform_free(s, False)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
