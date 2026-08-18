# -*- coding: utf-8 -*-
"""recheck_groups не должен ТИХО отключать уже классифицированную группу, если
правила фильтра позже ужесточились и её название перестало матчить keywords
(эмодзи-разделители, падежи и т.п. keywords не обязаны покрывать идеально).

Инцидент 04.08: после перевода classify_name на строгий drop-по-умолчанию,
recheck_groups отключил ДВЕ группы, у которых УЖЕ была вручную проставлена
категория «Мини-погрузчик» — потому что их точное написание («🅿️МИНИ🔛ПОГРУЗЧИК🅿️»)
не совпадало ни с одним ключевым словом дословно. drop обязан применяться
ТОЛЬКО к группам, которые и так ещё ничем не размечены.

Запуск: .venv/Scripts/python.exe tests/test_recheck_groups.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_recheck.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_recheck")
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_recheck.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus, DestGroup
from app.engine.manager import ENGINE
from sqlalchemy import select

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=55, company_name="RecheckТест")
        tid = t.id
        await repo.activate_subscription(s, t.id, days=30)
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000000055", is_source=True)
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        cat = await repo.add_category(s, tid, "Мини-погрузчик", ["мини-погрузчик", "мини погрузчик"])

        # 1) УЖЕ категоризирована руками, но название с эмодзи НЕ матчит keywords
        #    дословно — имитируем «ужесточение» фильтра ПОСЛЕ ручной категоризации.
        g1 = await repo.add_group(s, tid, Platform.telegram, "g1", "🅿️МИНИ🔛ПОГРУЗЧИК🅿️", account_id=aid)
        await repo.set_group_category(s, g1.id, cat.id, tenant_id=tid)
        g1_id = g1.id

        # 2) УЖЕ помечена universal вручную, а название само по себе теперь classify → drop
        g2 = await repo.add_group(s, tid, Platform.telegram, "g2", "Загадочное Название Чата",
                                  account_id=aid, is_universal=True)
        g2_id = g2.id

        # 3) НИКОГДА не классифицировалась (category=None, никаких флагов) и по
        #    текущим правилам явно drop — эта ДОЛЖНА отключиться.
        g3 = await repo.add_group(s, tid, Platform.telegram, "g3", "Заказы Москва МО", account_id=aid)
        g3_id = g3.id

        # 4) НИКОГДА не классифицировалась, но название явно «спецтех» — должна
        #    остаться живой И получить категорию/остаться common, не отключаться.
        g4 = await repo.add_group(s, tid, Platform.telegram, "g4", "Аренда спецтехники МСК", account_id=aid)
        g4_id = g4.id

    turned_off = await ENGINE.recheck_groups(tid)

    async with get_session() as s:
        r1 = await s.get(DestGroup, g1_id)
        r2 = await s.get(DestGroup, g2_id)
        r3 = await s.get(DestGroup, g3_id)
        r4 = await s.get(DestGroup, g4_id)

    check("группа 1 (категория проставлена вручную, keywords не матчат) НЕ отключена",
          r1.disabled is False)
    check("группа 1 сохранила свою категорию", r1.category_id is not None)
    check("группа 2 (universal вручную) НЕ отключена", r2.disabled is False)
    check("группа 2 сохранила is_universal=True", r2.is_universal is True)
    check("группа 3 (никогда не классифицирована, реально drop) — ОТКЛЮЧЕНА", r3.disabled is True)
    check("группа 3 попала в список turned_off", "Заказы Москва МО" in turned_off)
    check("группа 4 (никогда не классифицирована, явный спецтех) НЕ отключена", r4.disabled is False)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
