# -*- coding: utf-8 -*-
"""Чат-уровневый дедуп: одна заявка не попадает в чат дважды (в т.ч. от разных
менеджеров); повтор/другой менеджер шлёт в ДРУГИЕ чаты. Плюс паузы 8-25с.
Запуск: .venv/Scripts/python.exe tests/test_chat_dedup.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_chatdedup.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_chatdedup")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_p = ROOT / "data" / "test_chatdedup.db"
if _p.exists():
    _p.unlink()

from app.db import init_db, get_session
from app import repo
from app.models import Platform, AccountStatus

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class _FakeWorker:
    def __init__(self):
        self.started = True
        self.sent = []
    async def broadcast(self, text, group_ids, delay=(0, 0)):
        self.sent += list(group_ids)
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids), "failed": []}
    async def list_groups(self):
        return []


async def main():
    await init_db()
    from app.engine import manager as MGR
    from app.engine.manager import ENGINE

    # паузы стали человечнее
    check("паузы расширены до 8-25с (MAX)", MGR.MAX_DELAY == (8, 25))
    check("двойная доставка режется узким окном 25с", MGR.DOUBLE_DELIVERY_SEC == 25)

    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=1, company_name="Орг")
        tid = t.id
        await repo.activate_subscription(s, tid, days=0)
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000000001")
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        # 6 чатов (общие), лимит на заявку — 3
        for i in range(6):
            await repo.add_group(s, tid, Platform.telegram, f"-10{i}", f"чат{i}", account_id=aid)
        await repo.set_send_target(s, tid, 3)

    w = _FakeWorker()
    ENGINE._tg_workers[aid] = w
    ENGINE._acc_tenant[aid] = tid

    captured = []
    async def _fake_dispatch(tenant_id, res, plans, counts, chat_id=0, message_id=0, **kw):
        captured.append(sorted(g for p in plans for g in p[2]))
    ENGINE._dispatch = _fake_dispatch

    # ── заявка №1 (менеджер A) → 3 чата ──
    await ENGINE.handle_request(tid, "srcA", "m1", "#заявка нужен трал сегодня", source_account_id=aid)
    await asyncio.sleep(0.05)
    first = captured[-1] if captured else []
    check("первая рассылка ушла в 3 чата", len(first) == 3)

    # ── ТА ЖЕ заявка от ДРУГОГО менеджера (другой чат-источник srcB) → ДРУГИЕ 3 чата ──
    await ENGINE.handle_request(tid, "srcB", "m2", "#заявка нужен трал сегодня", source_account_id=aid)
    await asyncio.sleep(0.05)
    second = captured[-1] if len(captured) > 1 else []
    check("заявка от другого менеджера ушла в ДРУГИЕ 3 чата", len(second) == 3)
    check("ни один чат не получил заявку дважды", not (set(first) & set(second)))
    check("вместе покрыли все 6 чатов", sorted(set(first) | set(second)) ==
          ["-100", "-101", "-102", "-103", "-104", "-105"])

    # ── третий менеджер (srcC) — свободных чатов уже нет → 0 (в чат дважды не шлём) ──
    n_before = len(captured)
    await ENGINE.handle_request(tid, "srcC", "m3", "#заявка нужен трал сегодня", source_account_id=aid)
    await asyncio.sleep(0.05)
    third = captured[-1] if len(captured) > n_before else []
    check("третий менеджер: свободных чатов нет → рассылки нет", len(third) == 0)

    # ── ДВОЙНАЯ ДОСТАВКА (тот же текст за секунды) — режется целиком ──
    w2sent_before = len(captured)
    await ENGINE.handle_request(tid, "srcA", "m4", "#заявка другой запрос кран", source_account_id=aid)
    await asyncio.sleep(0.02)
    # то же самое сообщение приходит вторым событием сразу же (double-delivery)
    await ENGINE.handle_request(tid, "srcA", "m5", "#заявка другой запрос кран", source_account_id=aid)
    await asyncio.sleep(0.05)
    new_dispatches = len(captured) - w2sent_before
    check("двойная доставка за секунды → одна рассылка, не две", new_dispatches == 1)

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
