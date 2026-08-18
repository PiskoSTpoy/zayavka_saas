# -*- coding: utf-8 -*-
"""ФОНОВЫЕ ЗАДАЧИ ДВИЖКА НЕ ДОЛЖНЫ ЗАВИСЕТЬ ОТ НАЛИЧИЯ КАБИНЕТ-БОТА.

`all_tenants_with_bot` определяет «живую контору» через ТОКЕН её собственного
бота: `SELECT Tenant WHERE client_bot_token_enc != ""`. Пока у каждой конторы
был свой бот, это совпадало с «контора работает».

В едином боте своего бота нет НИ У КОГО. По той выборке все конторы разом стали
бы невидимыми для фона: не поднялись бы воркеры рассылки (то есть заявки просто
не уходили бы), не пришли суточные сводки, не собрались контакты, не обновились
группы. Причём молча — пустой список не ошибка.

Поэтому фон переведён на `all_active_tenants` (статус active ИЛИ есть свой бот
ИЛИ есть хоть один подключённый аккаунт). Старая выборка остаётся ровно там,
где смысл именно «у кого есть свой бот»: подъём легаси-кабинетов и счётчики
админ-панели.

Запуск: .venv/Scripts/python.exe tests/test_active_tenants.py"""
import asyncio
import os
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_activetenants.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_activetenants")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_dbf = ROOT / "data" / "test_activetenants.db"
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


async def main():
    await init_db()

    print("── 1. Кто попадает в выборку ──")
    async with get_session() as s:
        legacy = await repo.create_tenant(s, owner_tg_id=601, company_name="Со своим ботом")
        uni_acc = await repo.create_tenant(s, owner_tg_id=602, company_name="Без бота, с номером")
        uni_act = await repo.create_tenant(s, owner_tg_id=603, company_name="Без бота, активна")
        draft = await repo.create_tenant(s, owner_tg_id=604, company_name="Черновик")
        l_id, a_id, s_id, d_id = legacy.id, uni_acc.id, uni_act.id, draft.id
        await repo.set_client_bot(s, l_id, "111:AAA", "legacy_bot")
        await repo.add_account(s, a_id, Platform.whatsapp, "+79990000001")
        await repo.set_tenant_status(s, s_id, TenantStatus.active)
        # draft — только что заведена: ни бота, ни аккаунтов, статус created

    async with get_session() as s:
        with_bot = {t.id for t in await repo.all_tenants_with_bot(s)}
        active = {t.id for t in await repo.all_active_tenants(s)}

    check("контора со своим ботом — в обеих выборках",
          l_id in with_bot and l_id in active)
    check("контора БЕЗ бота, но с номером — в новой", a_id in active)
    check("…и НЕ в старой (вот она, потеря)", a_id not in with_bot)
    check("контора со статусом active — в новой", s_id in active)
    check("пустой черновик не подхватывается", d_id not in active)
    check("дублей нет", len(active) == len(set(active)))

    print("\n── 2. Легаси ничего не теряет ──")
    # Ключевая гарантия переезда: контора со своим ботом обслуживается ровно так
    # же, как раньше. Она проходит по ОБЕИМ выборкам, поэтому ни одна фоновая
    # задача её не пропустит.
    check("легаси-контора видна фону", l_id in active)
    async with get_session() as s:
        rows = await repo.all_active_tenants(s)
    check("порядок стабильный — по id", [t.id for t in rows] == sorted(t.id for t in rows))

    print("\n── 3. Где какая выборка стоит в коде ──")
    mgr = (ROOT / "app" / "engine" / "manager.py").read_text(encoding="utf-8")
    runner_src = (ROOT / "app" / "tenant" / "runner.py").read_text(encoding="utf-8")
    run_src = (ROOT / "run.py").read_text(encoding="utf-8")

    n_old = len(re.findall(r"all_tenants_with_bot\(", mgr))
    check("в движке осталась ровно ОДНА старая выборка", n_old == 1)
    # Она обязана быть именно подъёмом кабинет-ботов, а не чем-то ещё.
    hb = re.search(r"legacy = await repo\.all_tenants_with_bot\(s\)(.*?)"
                   r"\n            except asyncio\.CancelledError", mgr, re.S)
    check("и это подъём легаси-кабинетов", hb is not None
          and "start_tenant_bot" in hb.group(1))
    check("рядом взят отдельный список активных конторы",
          "tenants = await repo.all_active_tenants(s)" in mgr)
    # Ключевое разделение: бота поднимаем только легаси-конторам, а воркеры
    # рассылки — ВСЕМ активным. Перепутать — значит либо не поднять рассылку
    # конторе без бота, либо ломиться поднимать бота там, где его нет.
    body = hb.group(1) if hb else ""
    check("бота поднимаем по легаси", "for t in legacy:" in body)
    check("воркеры рассылки — по активным", "for t in tenants:" in body)
    check("и именно воркеры, а не боты",
          body.split("for t in tenants:")[-1].find("self.start_tenant(") >= 0
          if "for t in tenants:" in body else False)

    check("старт процесса поднимает воркеры по активным",
          "tenants = await repo.all_active_tenants(s)" in run_src)
    check("подъём кабинет-ботов в раннере остался по старой выборке",
          "all_tenants_with_bot" in runner_src)

    print("\n── 4. Фоновые задачи переведены поимённо ──")
    for fn in ("daily_lead_harvest", "daily_lead_digest_all", "_daily_manager_digest",
               "_daily_activity_report", "refresh_all_history", "daily_group_refresh",
               "check_channels_alive"):
        i = mgr.find(f"async def {fn}(")
        body = mgr[i:i + 2200] if i >= 0 else ""
        check(f"{fn} ходит по активным",
              i >= 0 and "all_tenants_with_bot" not in body)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
