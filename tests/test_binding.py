# -*- coding: utf-8 -*-
"""Тест привязки групп к категориям (repo) + что рассылка идёт по привязке.
Запуск: .venv/Scripts/python.exe tests/test_binding.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_bind.db'}"
_dbf = ROOT / "data" / "test_bind.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform
from app.engine import routing

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, 777, "БиндКонтора")
        tid = t.id
        c_mani = await repo.add_category(s, tid, "Манипулятор", ["манипулятор"])
        c_sam = await repo.add_category(s, tid, "Самосвал", ["самосвал"])
        g1 = await repo.add_group(s, tid, Platform.telegram, "g1", "Группа1")   # общий пул
        g2 = await repo.add_group(s, tid, Platform.telegram, "g2", "Группа2")
        g3 = await repo.add_group(s, tid, Platform.telegram, "g3", "Группа3")
        cmani, csam = c_mani.id, c_sam.id
        gid1, gid2, gid3 = g1.id, g2.id, g3.id

    # изначально всё в общем пуле
    async with get_session() as s:
        check("старт: 0 групп в Манипуляторе", await repo.count_groups_in_category(s, tid, cmani) == 0)

    # привязать g1 к манипулятору
    async with get_session() as s:
        now = await repo.toggle_group_category(s, gid1, cmani)
    check("toggle привязал g1 к манипулятору", now is True)
    async with get_session() as s:
        check("в манипуляторе 1 группа", await repo.count_groups_in_category(s, tid, cmani) == 1)

    # повторный toggle той же категории — отвязать (в общий пул)
    async with get_session() as s:
        now = await repo.toggle_group_category(s, gid1, cmani)
        g = await repo.get_group(s, gid1)
    check("повторный toggle убрал в общий пул", now is False and g.category_id is None)

    # привязать g1 к манипулятору, потом «перенести» в самосвал одним toggle
    async with get_session() as s:
        await repo.toggle_group_category(s, gid1, cmani)
    async with get_session() as s:
        now = await repo.toggle_group_category(s, gid1, csam)  # был в манипуляторе → переносим
        g = await repo.get_group(s, gid1)
    check("перенос между категориями", now is True and g.category_id == csam)

    # free-tech toggle
    async with get_session() as s:
        f = await repo.toggle_group_free(s, gid3)
    check("g3 отмечена свободной", f is True)
    async with get_session() as s:
        f = await repo.toggle_group_free(s, gid3)
    check("g3 снята со свободной", f is False)

    # интеграция с маршрутизацией: привяжем g2 к манипулятору, заявка-манипулятор → g2
    async with get_session() as s:
        await repo.toggle_group_category(s, gid2, cmani)
        groups = await repo.list_groups(s, tid)
        cats = await repo.list_categories(s, tid)
    grefs = [routing.GroupRef(g.id, g.platform.value, g.group_id, g.title, g.category_id) for g in groups]
    crefs = [routing.CatRef(c.id, c.name, c.keywords) for c in cats]
    res = routing.route("нужен манипулятор #заявка", crefs)
    sel = routing.select_groups(grefs, "telegram", {c.id for c in res.matched}, target=10)
    sel_ids = {g.group_id for g in sel}
    check("заявка-манипулятор включает привязанную g2", "g2" in sel_ids)
    # g1 в самосвале → в заявку-манипулятор не попадает (ни профиль, ни общий пул)
    check("g1 (самосвал) НЕ в заявке-манипуляторе", "g1" not in sel_ids)
    # g3 в общем пуле → может войти добором
    check("g3 (общий пул) доступна добором", "g3" in sel_ids)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
