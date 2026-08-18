# -*- coding: utf-8 -*-
"""Источник ЗАМЕНЯЕТСЯ, а не добавляется (иначе слушаются несколько групп → спам).
Запуск: .venv/Scripts/python.exe tests/test_source_replace.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_srcrep.db'}"
_dbf = ROOT / "data" / "test_srcrep.db"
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
        t = await repo.create_tenant(s, owner_tg_id=1, company_name="X")
        tid = t.id
        await repo.set_source(s, tid, Platform.max, "-111", "Источник A")
        await repo.set_source(s, tid, Platform.max, "-222", "Источник B")  # должен ЗАМЕНИТЬ
    async with get_session() as s:
        srcs = await repo.list_sources(s, tid)
    max_srcs = [x for x in srcs if x.platform == Platform.max]
    check("после двух set_source остался ОДИН MAX-источник", len(max_srcs) == 1)
    check("остался последний выбранный (-222)", max_srcs and max_srcs[0].chat_id == "-222")

    # разные платформы не мешают друг другу
    async with get_session() as s:
        await repo.set_source(s, tid, Platform.telegram, "-333", "TG источник")
    async with get_session() as s:
        srcs = await repo.list_sources(s, tid)
    check("TG-источник добавился отдельно (не затёр MAX)",
          any(x.chat_id == "-222" for x in srcs) and any(x.chat_id == "-333" for x in srcs))
    check("всего источников 2 (MAX + TG)", len(srcs) == 2)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
