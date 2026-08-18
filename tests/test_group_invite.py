# -*- coding: utf-8 -*-
"""Ссылка-приглашение группы хранится у источника и у чата отчётов — чтобы клиент
мог ПЕРЕЙТИ в уже созданную группу, а не плодить новые. Переназначение источника
НЕ затирает ссылку. Запуск: .venv/Scripts/python.exe tests/test_group_invite.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_ginvite.db'}"
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_p = ROOT / "data" / "test_ginvite.db"
if _p.exists():
    _p.unlink()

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
        t = await repo.create_tenant(s, owner_tg_id=1, company_name="Орг")
        tid = t.id

    LINK = "https://t.me/+AbCdEf123"
    # ── источник с ссылкой ──
    async with get_session() as s:
        await repo.set_source(s, tid, Platform.telegram, "-100123", "Незакрытые заявки", invite=LINK)
    async with get_session() as s:
        srcs = await repo.list_sources(s, tid)
        tg = next((x for x in srcs if x.platform == Platform.telegram), None)
        check("источник сохранил ссылку-приглашение", tg is not None and tg.invite_link == LINK)

    # ── переназначение того же источника БЕЗ ссылки не затирает её ──
    async with get_session() as s:
        await repo.set_source(s, tid, Platform.telegram, "-100123", "Незакрытые заявки 2")
    async with get_session() as s:
        tg = next((x for x in await repo.list_sources(s, tid) if x.platform == Platform.telegram), None)
        check("переназначение без ссылки СОХРАНило прежнюю", tg is not None and tg.invite_link == LINK)
        check("название при этом обновилось", tg.title == "Незакрытые заявки 2")

    # ── чат отчётов с ссылкой ──
    RLINK = "https://t.me/+ReportXyz"
    async with get_session() as s:
        await repo.set_report_chat(s, tid, Platform.telegram, "-100999", "Отчёты", invite=RLINK)
    async with get_session() as s:
        rc = await repo.get_report_chat(s, tid)
        check("чат отчётов сохранил ссылку", rc is not None and rc.invite_link == RLINK)
    # переназначение без ссылки не затирает
    async with get_session() as s:
        await repo.set_report_chat(s, tid, Platform.telegram, "-100999", "Отчёты 2")
    async with get_session() as s:
        rc = await repo.get_report_chat(s, tid)
        check("отчёты: ссылка сохранена при переназначении", rc.invite_link == RLINK and rc.title == "Отчёты 2")

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
