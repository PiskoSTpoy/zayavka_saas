# -*- coding: utf-8 -*-
"""ЛИМИТ «ГРУПП НА ЗАЯВКУ»: НА КАЖДЫЙ НОМЕР ИЛИ ВСЕГО НА ЗАЯВКУ.

Разбор 17.08. Владелец был уверен, что тег #общий «размазывает» желаемый охват
по номерам поровну: поставил 20 — уйдёт 20. На деле #общий ДОБАВЛЯЕТ номера в
рассылку (allowed_accs = None), а лимит применялся к КАЖДОМУ отдельно. На живой
базе это 7 активных номеров × 20 = ~134 сообщения на одну заявку — ровно то, на
что жаловался клиент («вручную я шлю максимум 50 чатов, а бот 100-200»).

В коде при этом жил комментарий «ПОТОЛОК НА ВСЮ ЗАЯВКУ по всем номерам», прямо
противоречащий тому, что делал код рядом.

Теперь это ЯВНЫЙ ВЫБОР владельца (send_target_scope):
  per_account — как было всегда (дефолт: смена поведения на живых клиентах —
                их решение, а не молчаливая правка);
  total       — N чатов на всю заявку, поровну между номерами.

Плюс здесь же — разнос старта номеров во времени: раньше все планы уходили в
asyncio.gather разом, и семь сессий одной конторы с одного IP начинали слать в
одну секунду.

Запуск: .venv/Scripts/python.exe tests/test_target_scope.py"""
import asyncio
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_scope.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_scope")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_dbf = ROOT / "data" / "test_scope.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


class FakeWorker:
    def __init__(self):
        self.started = True

    async def broadcast(self, text, group_ids, delay=(0, 0)):
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids), "failed": []}

    async def list_groups(self):
        return []


async def main():
    await init_db()
    from app.engine.manager import ENGINE

    # Три Telegram-номера, у каждого свои 50 групп — как у живой конторы, где
    # номера сидят в разных чатах.
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=1, company_name="Орг")
        tid = t.id
        await repo.activate_subscription(s, tid, days=0)
        aids = []
        for k in range(3):
            acc = await repo.add_account(s, tid, Platform.telegram, f"+7000000000{k}")
            await repo.set_account_status(s, acc.id, AccountStatus.active)
            aids.append(acc.id)
            for i in range(50):
                await repo.add_group(s, tid, Platform.telegram,
                                     f"-{k}{i:03}", f"чат{k}_{i}", account_id=acc.id)
        await repo.set_send_target(s, tid, 20)

    for aid in aids:
        ENGINE._tg_workers[aid] = FakeWorker()
        ENGINE._acc_tenant[aid] = tid

    captured = []

    async def fake_dispatch(tenant_id, res, plans, counts, chat_id=0, message_id=0, **kw):
        captured.append(sum(len(p[2]) for p in plans))
    ENGINE._dispatch = fake_dispatch

    print("── 1. Дефолт — прежнее поведение (на каждый номер) ──")
    async with get_session() as s:
        check("по умолчанию per_account (живым клиентам ничего молча не меняем)",
              await repo.get_send_target_scope(s, tid) == "per_account")

    captured.clear()
    await ENGINE.handle_request(tid, "src", "m1", "#заявка нужен трал раз",
                                source_account_id=aids[0])
    await asyncio.sleep(0.05)
    per_acc_total = captured[-1] if captured else 0
    check("3 номера × 20 = 60 чатов на ОДНУ заявку", per_acc_total == 60)
    check("то самое «поставил 20, а ушло втрое больше»", per_acc_total > 20)

    print("\n── 2. Режим «всего на заявку» ──")
    async with get_session() as s:
        await repo.set_send_target_scope(s, tid, "total")
        check("режим сохранён", await repo.get_send_target_scope(s, tid) == "total")

    captured.clear()
    await ENGINE.handle_request(tid, "src", "m2", "#заявка нужен трал два",
                                source_account_id=aids[0])
    await asyncio.sleep(0.05)
    total_mode = captured[-1] if captured else 0
    check("ушло РОВНО 20 чатов, как и задано", total_mode == 20)
    check("это втрое меньше прежнего", total_mode < per_acc_total)

    print("\n── 3. Бюджет делится между номерами, а не съедается первым ──")
    captured_plans = []

    async def capture_plans(tenant_id, res, plans, counts, chat_id=0, message_id=0, **kw):
        captured_plans.append([(p[0], len(p[2])) for p in plans])
    ENGINE._dispatch = capture_plans

    await ENGINE.handle_request(tid, "src", "m3", "#заявка нужен трал три",
                                source_account_id=aids[0])
    await asyncio.sleep(0.05)
    plans = captured_plans[-1] if captured_plans else []
    check("задействованы все три номера, а не один", len(plans) == 3)
    check("суммарно ровно 20", sum(n for _, n in plans) == 20)
    check("доли примерно равны (7/7/6, а не 20/0/0)",
          plans and max(n for _, n in plans) - min(n for _, n in plans) <= 1)

    print("\n── 4. «Все подходящие» (0) режим не ломает ──")
    async with get_session() as s:
        await repo.set_send_target(s, tid, 0)
    ENGINE._dispatch = fake_dispatch
    captured.clear()
    await ENGINE.handle_request(tid, "src", "m4", "#заявка нужен трал четыре",
                                source_account_id=aids[0])
    await asyncio.sleep(0.05)
    check("при «все» лимит не применяется — ушло всё, что есть",
          captured and captured[-1] == 150)

    print("\n── 5. Разнос старта номеров во времени ──")
    from app.engine import manager as MGR
    check("константа задержки задана", hasattr(MGR, "ACCOUNT_STAGGER"))
    lo, hi = MGR.ACCOUNT_STAGGER
    check("задержка осмысленная (секунды, не мгновенно и не минуты)",
          0 < lo < hi <= 30)
    src = (ROOT / "app" / "engine" / "manager.py").read_text(encoding="utf-8")
    check("первый номер стартует сразу, остальные с задержкой",
          "if idx:" in src and "ACCOUNT_STAGGER" in src)
    check("планы больше не уходят в gather одной пачкой",
          "_run_staggered" in src and "*[_run(*p) for p in plans]" not in src)

    for aid in aids:
        ENGINE._tg_workers.pop(aid, None)
        ENGINE._acc_tenant.pop(aid, None)
    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
