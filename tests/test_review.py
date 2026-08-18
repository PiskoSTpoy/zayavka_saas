# -*- coding: utf-8 -*-
"""Тест repo-операций экрана «проверь и поправь»: remove_group + group_ids_set.
Запуск: .venv/Scripts/python.exe tests/test_review.py (ВРЕМЕННАЯ БД)."""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_review.db'}"
_dbf = ROOT / "data" / "test_review.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=555, company_name="Тест")
        tid = t.id
        g_ok = await repo.add_group(s, tid, Platform.telegram, "-100111", "Самосвалы МСК")
        g_bad = await repo.add_group(s, tid, Platform.telegram, "-100222", "Карьерный форум")  # ложное
        await repo.add_group(s, tid, Platform.max, "-333", "MAX спец")

    async with get_session() as s:
        ids = await repo.group_ids_set(s, tid, Platform.telegram)
    check("group_ids_set: обе TG-группы на месте", ids == {"-100111", "-100222"})

    # убираем ложное срабатывание
    async with get_session() as s:
        removed = await repo.remove_group(s, g_bad.id)
    check("remove_group: вернул True", removed is True)

    # ИЗМЕНЕНО 28.07.2026: remove_group теперь МЯГКОЕ (disabled=True), строка остаётся.
    # Раньше строка удалялась физически — и следующий авто-подбор групп возвращал
    # убранный клиентом чат обратно в рассылку (клиент выключал одно и то же по кругу).
    # Поэтому проверяем не исчезновение записи, а что группа выключена и не рассылается.
    async with get_session() as s:
        all_tg = await repo.list_groups(s, tid, Platform.telegram)
        all_all = await repo.list_groups(s, tid)
    bad = next(g for g in all_tg if g.group_id == "-100222")
    good = next(g for g in all_tg if g.group_id == "-100111")
    check("убранная группа помечена disabled", bad.disabled is True)
    check("рабочая группа не затронута", good.disabled is False)
    check("запись сохранена (импорт не вернёт её обратно)", len(all_tg) == 2)
    check("MAX-группа не затронута (всего 3)", len(all_all) == 3)

    # вернуть в рассылку
    async with get_session() as s:
        back = await repo.enable_group(s, g_bad.id)
    async with get_session() as s:
        bad2 = next(g for g in await repo.list_groups(s, tid, Platform.telegram)
                    if g.group_id == "-100222")
    check("enable_group вернул группу в рассылку", back is True and bad2.disabled is False)

    # несуществующий id → False
    async with get_session() as s:
        again = await repo.remove_group(s, 999999)
    check("remove_group несуществующего → False", again is False)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
