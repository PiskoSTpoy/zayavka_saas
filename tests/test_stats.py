# -*- coding: utf-8 -*-
"""Фаза 2: учёт статистики заявок (по менеджерам, закрытые/незакрытые, охват).
Запуск: .venv/Scripts/python.exe tests/test_stats.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_stats.db'}"
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
_p = ROOT / "data" / "test_stats.db"
if _p.exists():
    _p.unlink()

from app.db import init_db, get_session
from app import repo

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


async def main():
    await init_db()
    MGR_A, MGR_B = 111, 222
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=1, company_name="Орг")
        tid = t.id
        await repo.add_member(s, tid, MGR_A, display_name="Саша")
        await repo.add_member(s, tid, MGR_B, display_name="Игорь")

    # ── записываем заявки ──
    async with get_session() as s:
        await repo.record_request(s, tid, MGR_A, 10, "src-A", "m1", "Заявка", "Манипулятор", 20)
        await repo.record_request(s, tid, MGR_A, 10, "src-A", "m2", "Заявка", "Самосвал", 15)
        await repo.record_request(s, tid, MGR_B, 20, "src-B", "m3", "Заявка", "Кран", 30)
    # дубль той же заявки не плодит строку
    async with get_session() as s:
        dup = await repo.record_request(s, tid, MGR_A, 10, "src-A", "m1", "Заявка", "Манипулятор", 20)
    check("повторная запись той же заявки игнорируется", dup is None)

    # ── охват (доставлено) ──
    async with get_session() as s:
        await repo.set_request_delivered(s, tid, "src-A", "m1", 18)
        await repo.set_request_delivered(s, tid, "src-A", "m2", 15)
        await repo.set_request_delivered(s, tid, "src-B", "m3", 25)

    # ── закрытие ──
    async with get_session() as s:
        closed = await repo.close_request(s, tid, "src-A", "m1")
        check("заявка закрывается", closed)
        again = await repo.close_request(s, tid, "src-A", "m1")
        check("повторное закрытие → False", not again)

    check("детектор закрытия ловит «закрыто»", repo.looks_closed("Манипулятор ЗАКРЫТО"))
    check("детектор ловит галочку ✅", repo.looks_closed("готово ✅"))
    check("обычный текст не считается закрытым", not repo.looks_closed("нужен манипулятор"))

    # ── сводка по менеджерам ──
    async with get_session() as s:
        stats = await repo.manager_stats(s, tid, days=7)
    by = {row["manager_tg_id"]: row for row in stats}
    check("две строки статистики (2 менеджера)", len(stats) == 2)
    check("Саша: 2 заявки", by[MGR_A]["total"] == 2)
    check("Саша: 1 закрыта, 1 открыта", by[MGR_A]["closed"] == 1 and by[MGR_A]["open"] == 1)
    check("Саша: средний охват (18+15)/2 = 16", by[MGR_A]["avg_reach"] == 16)
    check("Игорь: 1 заявка, 0 закрыто", by[MGR_B]["total"] == 1 and by[MGR_B]["closed"] == 0)
    check("сортировка по числу заявок (Саша первый)", stats[0]["manager_tg_id"] == MGR_A)

    # ── имена менеджеров ──
    async with get_session() as s:
        check("имя менеджера из команды", await repo.manager_name(s, tid, MGR_A) == "Саша")
        check("NULL-менеджер → «владелец»",
              "владелец" in await repo.manager_name(s, tid, None))

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
