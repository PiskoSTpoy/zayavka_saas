# -*- coding: utf-8 -*-
"""Фаза 1: маршрутизация заявок по менеджеру. Заявка менеджера A → только по
группам аккаунтов A; заявка B → по группам B. NULL-менеджер → общий пул.
Запуск: .venv/Scripts/python.exe tests/test_per_manager.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_permgr.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_permgr")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_p = ROOT / "data" / "test_permgr.db"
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
    """Ловит, в какие группы ушла рассылка."""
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
    from app.engine.manager import ENGINE

    MGR_A, MGR_B = 111, 222
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=1, company_name="Орг")
        tid = t.id
        await repo.activate_subscription(s, tid, days=0)
        # менеджер A: аккаунт + его группы
        accA = await repo.add_account(s, tid, Platform.telegram, "+70000000001", manager_tg_id=MGR_A)
        await repo.set_account_status(s, accA.id, AccountStatus.active)
        # менеджер B: аккаунт + его группы
        accB = await repo.add_account(s, tid, Platform.telegram, "+70000000002", manager_tg_id=MGR_B)
        await repo.set_account_status(s, accB.id, AccountStatus.active)
        aA, aB = accA.id, accB.id
        await repo.add_group(s, tid, Platform.telegram, "-100A", "чат A", account_id=aA)
        await repo.add_group(s, tid, Platform.telegram, "-100B", "чат B", account_id=aB)

    # проверим карту менеджеров
    async with get_session() as s:
        mp = await repo.account_manager_map(s, tid)
    check("account_manager_map: аккаунты привязаны к менеджерам",
          mp[aA] == MGR_A and mp[aB] == MGR_B)

    # подменяем воркеров и dispatch, ловим план рассылки
    wA, wB = _FakeWorker(), _FakeWorker()
    ENGINE._tg_workers[aA] = wA
    ENGINE._tg_workers[aB] = wB
    ENGINE._acc_tenant[aA] = tid
    ENGINE._acc_tenant[aB] = tid

    captured = {}
    async def _fake_dispatch(tenant_id, res, plans, counts, chat_id=0, message_id=0, **kw):
        # plans: (label, worker, group_ids, delay, platform, acc_id)
        captured["groups"] = sorted(g for p in plans for g in p[2])
        captured["accs"] = sorted(p[5] for p in plans)
    ENGINE._dispatch = _fake_dispatch

    # ── заявка ОТ менеджера A (source_account_id=aA) → только группа A ──
    captured.clear()
    await ENGINE.handle_request(tid, "-src-A", "m1", "#заявка манипулятор", source_account_id=aA)
    await asyncio.sleep(0.05)
    check("заявка менеджера A ушла ТОЛЬКО в его группу", captured.get("groups") == ["-100A"])
    check("задействован только аккаунт A", captured.get("accs") == [aA])

    # ── заявка ОТ менеджера B → только группа B ──
    captured.clear()
    await ENGINE.handle_request(tid, "-src-B", "m2", "#заявка самосвал", source_account_id=aB)
    await asyncio.sleep(0.05)
    check("заявка менеджера B ушла ТОЛЬКО в его группу", captured.get("groups") == ["-100B"])
    check("задействован только аккаунт B", captured.get("accs") == [aB])

    # ── без source_account_id (владелец/старый тенант) → ОБЩИЙ пул (обе группы) ──
    captured.clear()
    await ENGINE.handle_request(tid, "-src", "m3", "#заявка кран")  # без менеджера
    await asyncio.sleep(0.05)
    check("без менеджера рассылка идёт по ВСЕМ группам (обратная совместимость)",
          captured.get("groups") == ["-100A", "-100B"])

    # ── аккаунт без менеджера (NULL) → тоже общий пул ──
    async with get_session() as s:
        accC = await repo.add_account(s, tid, Platform.telegram, "+70000000003")  # без manager
        await repo.set_account_status(s, accC.id, AccountStatus.active)
    async with get_session() as s:
        mp2 = await repo.account_manager_map(s, tid)
    check("аккаунт без менеджера имеет NULL", mp2[accC.id] is None)
    captured.clear()
    await ENGINE.handle_request(tid, "-src", "m4", "#заявка экскаватор срочно", source_account_id=accC.id)
    await asyncio.sleep(0.05)
    check("заявка с NULL-менеджера → общий пул (не фильтруем)",
          captured.get("groups") == ["-100A", "-100B"])

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
