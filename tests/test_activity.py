# -*- coding: utf-8 -*-
"""Приоритет ЖИВЫМ группам: заявка уходит сначала в активные профильные,
потом в активные общие, дальше по убыванию активности. Рейтинг хранится в БД.
Запуск: .venv/Scripts/python.exe tests/test_activity.py"""
import asyncio, datetime as _dt, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_activity.db'}"
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_activity.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform
from app.engine.routing import GroupRef, select_groups

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


# ---------- 1. чистая логика выбора по активности ----------
prof = [GroupRef(id=i, platform="max", group_id=f"p{i}", category_id=7) for i in range(4)]
comm = [GroupRef(id=100+i, platform="max", group_id=f"c{i}", category_id=None) for i in range(4)]
# активность: p1 (80), p3 (60) — живые профильные; c2 (150), c0 (120) — живые общие
act = {"p0": 5, "p1": 80, "p2": 0, "p3": 60, "c0": 120, "c1": 10, "c2": 150, "c3": 3}

sel = select_groups(prof + comm, "max", {7}, target=2, cursors={}, pool_key="t",
                    activity=act, active_min_profile=50, active_min_common=100)
gids = [g.group_id for g in sel]
check("target=2 → две САМЫЕ активные профильные (p1, p3)", set(gids) == {"p1", "p3"})

sel = select_groups(prof + comm, "max", {7}, target=4, cursors={}, pool_key="t",
                    activity=act, active_min_profile=50, active_min_common=100)
gids = [g.group_id for g in sel]
check("target=4 → 2 живые профильные + добор профильными по убыванию",
      gids[:2] == ["p1", "p3"] and len(gids) == 4)

# профильных всего 4; target 6 → добор общими, СНАЧАЛА живые общие (c2,c0)
sel = select_groups(prof + comm, "max", {7}, target=6, cursors={}, pool_key="t",
                    activity=act, active_min_profile=50, active_min_common=100)
gids = [g.group_id for g in sel]
check("добор общими начинается с самых живых (c2, c0)", set(gids[4:6]) == {"c2", "c0"})
check("все 4 профильные вошли раньше общих", set(gids[:4]) == {"p0", "p1", "p2", "p3"})

# порог 0 / выключено → приоритета нет, работает обычная ротация
sel_off = select_groups(prof + comm, "max", {7}, target=2, cursors={}, pool_key="t2",
                        activity=act, active_min_profile=0, active_min_common=0)
check("приоритет выключен → выбор без сортировки по активности", len(sel_off) == 2)

# группы без данных активности не выбрасываются
sel_new = select_groups(prof, "max", {7}, target=4, cursors={}, pool_key="t3",
                        activity={}, active_min_profile=50, active_min_common=100)
check("нет данных активности → группы всё равно получают заявки", len(sel_new) == 4)

# --- ОТСЕВ МЁРТВЫХ: не слать туда, где активность ниже порога ---
sel_dead = select_groups(prof + comm, "max", {7}, target=99, cursors={}, pool_key="t4",
                         activity=act, dead_max_per_day=10)
gids_dead = {g.group_id for g in sel_dead}
# порог «меньше 10»: p0=5, p2=0, c3=3 — мёртвые; c1=10 РОВНО на пороге → остаётся
check("мёртвые чаты (<10 сообщ./сут) исключены", not ({"p0", "p2", "c3"} & gids_dead))
check("группа ровно на пороге (10) остаётся", "c1" in gids_dead)
check("живые чаты остались", {"p1", "p3", "c0", "c2"} <= gids_dead)

# группа БЕЗ статистики не отсеивается (свежая, ещё не наблюдали)
fresh = [GroupRef(id=900, platform="max", group_id="new1", category_id=7)]
sel_fresh = select_groups(prof + fresh, "max", {7}, target=99, cursors={}, pool_key="t5",
                          activity=act, dead_max_per_day=10)
check("группа без статистики НЕ отсеивается",
      "new1" in {g.group_id for g in sel_fresh})

# отсев выключен (0) → шлём во всё
sel_off = select_groups(prof + comm, "max", {7}, target=99, cursors={}, pool_key="t6",
                        activity=act, dead_max_per_day=0)
check("отсев выключен → мёртвые тоже получают", len(sel_off) == 8)


# ---------- 2. рейтинг ХРАНИТСЯ В БД (переживает рестарт) ----------
async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=77, company_name="Актив")
        tid = t.id
        await repo.bump_activity(s, tid, Platform.max, {"g1": 30, "g2": 5})
        await repo.bump_activity(s, tid, Platform.max, {"g1": 25})   # добавка в тот же день
    async with get_session() as s:
        m = await repo.activity_map(s, tid, Platform.max)
    # ОБНОВЛЕНО 29.07 вместе с фиксом занижения: activity_map отдаёт не сумму за день,
    # а ТЕМП «сообщений в сутки». Сегодняшний день неполный, поэтому 55 сообщений,
    # набранные к середине дня, — это больше 55 в сутки. Старое ожидание (ровно 55)
    # проверяло как раз ту ошибку, из-за которой живые чаты не проходили порог.
    check("активность накоплена и сложена (g1 >= 55 в сутки)", m.get("g1", 0) >= 55)
    check("вторая группа тоже учтена (g2 >= 5 в сутки)", m.get("g2", 0) >= 5)
    check("темп в сутки пропорционален (g1 ровно в 11 раз больше g2)",
          abs(m.get("g1", 0) / max(m.get("g2", 1), 0.001) - 11) < 0.01)

    check("чужая платформа пуста", not await _tg_map(tid))

    # полные прошедшие сутки считаются ТОЧНО, без экстраполяции
    async with get_session() as s:
        yday = _dt.date.today() - _dt.timedelta(days=1)
        await repo.bump_activity(s, tid, Platform.telegram, {"y1": 40}, day=yday)
    async with get_session() as s:
        my = await repo.activity_map(s, tid, Platform.telegram)
    check("за полные прошедшие сутки — ровно 40/сутки", round(my.get("y1", 0)) == 40)

    # повторное чтение истории НЕ должно удваивать статистику (идемпотентность)
    async with get_session() as s:
        await repo.set_activity_day(s, tid, Platform.telegram, {"y1": 40}, day=yday)
        await repo.set_activity_day(s, tid, Platform.telegram, {"y1": 40}, day=yday)
    async with get_session() as s:
        my2 = await repo.activity_map(s, tid, Platform.telegram)
    check("повторный проход по истории не удваивает счётчик",
          round(my2.get("y1", 0)) == 40)
    async with get_session() as s:
        await repo.set_activity_day(s, tid, Platform.telegram, {"y1": 12}, day=yday)
    async with get_session() as s:
        my3 = await repo.activity_map(s, tid, Platform.telegram)
    check("свежая история вытесняет устаревшую цифру", round(my3.get("y1", 0)) == 12)

    # настройки порогов
    async with get_session() as s:
        cfg = await repo.get_activity_settings(s, tid)
    check("дефолты порогов: 50 профиль / 100 общие",
          cfg["active_min_profile"] == 50 and cfg["active_min_common"] == 100 and cfg["enabled"])
    async with get_session() as s:
        await repo.set_activity_settings(s, tid, enabled=False, active_min_profile=20)
        cfg2 = await repo.get_activity_settings(s, tid)
    check("настройки сохраняются", cfg2["enabled"] is False and cfg2["active_min_profile"] == 20)

    # очистка старых срезов не трогает свежие
    async with get_session() as s:
        removed = await repo.cleanup_activity(s, keep_days=30)
        m2 = await repo.activity_map(s, tid, Platform.max)
    check("очистка старого не удалила сегодняшние данные", m2.get("g1", 0) > 0)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


async def _tg_map(tid):
    async with get_session() as s:
        return await repo.activity_map(s, tid, Platform.telegram)


if __name__ == "__main__":
    asyncio.run(main())
