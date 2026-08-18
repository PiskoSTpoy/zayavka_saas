# -*- coding: utf-8 -*-
"""ФУНДАМЕНТ ЕДИНОГО БОТА: контора определяется ПО ПОЛЬЗОВАТЕЛЮ.

Сейчас «чья это контора» отвечает ТОКЕН БОТА: runner кладёт tenant_id в
Dispatcher один раз при старте (runner.py:87), и все ~300 упоминаний tenant_id
в кабинете берутся оттуда. В едином боте Dispatcher один на всех — положить в
него одну контору нельзя, иначе каждый пользователь получит ЧУЖОЙ кабинет со
всеми её аккаунтами, группами и заявками. Значит контору надо вычислять на
каждый апдейт, по пользователю.

Готового резолвера в проекте не было: list_tenants_by_owner видит только
владение, find_tenant_for_user — только членство и возвращает ОДНУ контору.

Здесь проверяется этот фундамент, включая главное — ЧУЖУЮ КОНТОРУ ВЫБРАТЬ
НЕЛЬЗЯ (переключение приходит кнопкой, то есть id управляется клиентом).

Запуск: .venv/Scripts/python.exe tests/test_uni_resolve.py"""
import asyncio
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_uniresolve.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_uniresolve")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_dbf = ROOT / "data" / "test_uniresolve.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, TenantStatus

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


BOSS = 111      # владеет двумя конторами
WORKER = 222    # сотрудник конторы A, своей не имеет
STRANGER = 333  # никто


async def main():
    await init_db()
    async with get_session() as s:
        a = await repo.create_tenant(s, owner_tg_id=BOSS, company_name="Контора A")
        b = await repo.create_tenant(s, owner_tg_id=BOSS, company_name="Контора B")
        c = await repo.create_tenant(s, owner_tg_id=999, company_name="Чужая C")
        a_id, b_id, c_id = a.id, b.id, c.id
        # Владелец почти всегда ещё и TenantMember — резолвер обязан схлопнуть дубль.
        await repo.ensure_owner_member(s, a_id, BOSS)
        await repo.ensure_owner_member(s, b_id, BOSS)
        await repo.add_member(s, a_id, WORKER, "Сотрудник")

    print("── 1. Все конторы пользователя: владение ∪ команда ──")
    async with get_session() as s:
        boss_t = await repo.list_tenants_of_user(s, BOSS)
        work_t = await repo.list_tenants_of_user(s, WORKER)
        none_t = await repo.list_tenants_of_user(s, STRANGER)
    check("у владельца ровно 2 конторы", [t.id for t in boss_t] == [a_id, b_id])
    check("дублей нет, хотя он же и TenantMember", len(boss_t) == len(set(t.id for t in boss_t)))
    check("сотрудник видит контору, которой не владеет", [t.id for t in work_t] == [a_id])
    check("чужая контора сотруднику не видна", all(t.id != c_id for t in work_t))
    check("посторонний не видит ничего", none_t == [])

    print("\n── 2. Резолв активной конторы ──")
    async with get_session() as s:
        tid_w, all_w = await repo.resolve_user_tenant(s, WORKER)
        tid_s, all_s = await repo.resolve_user_tenant(s, STRANGER)
        tid_b, all_b = await repo.resolve_user_tenant(s, BOSS)
    check("одна контора — выбирается молча, без экрана выбора", tid_w == a_id)
    check("ноль контор — None (это онбординг, а не отказ)", tid_s is None and all_s == [])
    check("две конторы и выбора не было — None", tid_b is None)
    check("но список для экрана выбора отдан", len(all_b) == 2)

    print("\n── 3. Выбор конторы: чужую подставить нельзя ──")
    async with get_session() as s:
        good = await repo.set_current_tenant(s, BOSS, b_id)
        bad = await repo.set_current_tenant(s, WORKER, c_id)   # подделка callback_data
    check("свою контору выбрать можно", good is True)
    check("ЧУЖУЮ выбрать нельзя", bad is False)
    async with get_session() as s:
        cur_b = await repo.get_current_tenant_id(s, BOSS)
        cur_w = await repo.get_current_tenant_id(s, WORKER)
    check("выбор владельца сохранён", cur_b == b_id)
    check("после отказа ключ НЕ записан", cur_w is None)
    async with get_session() as s:
        tid_b2, _ = await repo.resolve_user_tenant(s, BOSS)
    check("резолв уважает сохранённый выбор", tid_b2 == b_id)

    print("\n── 4. Исключили из команды — доступ пропадает сразу ──")
    async with get_session() as s:
        await repo.set_current_tenant(s, WORKER, a_id)
    async with get_session() as s:
        check("до исключения контора активна",
              await repo.get_current_tenant_id(s, WORKER) == a_id)
    async with get_session() as s:
        await repo.remove_member(s, a_id, WORKER)
    async with get_session() as s:
        after = await repo.get_current_tenant_id(s, WORKER)
        raw = await repo.get_setting(s, f"cur_tenant:{WORKER}", "")
    check("после исключения контора больше не отдаётся", after is None)
    check("и протухший ключ стёрт, а не оставлен жить", raw == "")

    print("\n── 5. Конторы для движка: не по наличию бота ──")
    # all_tenants_with_bot считает живой контору по ТОКЕНУ кабинет-бота. В едином
    # боте своего бота нет ни у кого — по той выборке все конторы разом стали бы
    # невидимыми для фоновых задач: ни воркеров, ни сводок, ни сбора контактов.
    async with get_session() as s:
        await repo.set_client_bot(s, a_id, "111:AAA", "a_bot")       # легаси-контора
        await repo.add_account(s, b_id, Platform.whatsapp, "+79990000000")
        await repo.set_tenant_status(s, c_id, TenantStatus.active)
    async with get_session() as s:
        with_bot = {t.id for t in await repo.all_tenants_with_bot(s)}
        active = {t.id for t in await repo.all_active_tenants(s)}
    check("легаси-контора (свой бот) видна обеим выборкам",
          a_id in with_bot and a_id in active)
    check("контора без бота, но с аккаунтом — видна новой", b_id in active)
    check("…и НЕ видна старой (в этом и была бы потеря)", b_id not in with_bot)
    check("контора со статусом active — видна новой", c_id in active)
    async with get_session() as s:
        rows = await repo.all_active_tenants(s)
    check("порядок стабильный (по id)", [t.id for t in rows] == sorted(t.id for t in rows))
    check("одна строка на контору", len(rows) == len({t.id for t in rows}))

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
