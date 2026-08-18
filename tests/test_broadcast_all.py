# -*- coding: utf-8 -*-
"""Тумблер ОХВАТА: broadcast_all=False (по умолчанию) → заявка от менеджера уходит
ТОЛЬКО по его чатам; broadcast_all=True → по чатам ВСЕХ менеджеров (макс. охват).
Запуск: .venv/Scripts/python.exe tests/test_broadcast_all.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_ball.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_ball")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_p = ROOT / "data" / "test_ball.db"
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


class FakeWorker:
    def __init__(self):
        self.started = self._started = True
        self.sent = []
    async def broadcast(self, text, group_ids, delay=(0, 0)):
        self.sent += list(group_ids)
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids)}
    async def list_groups(self):
        return []
    async def stop(self):
        self.started = self._started = False


async def main():
    await init_db()
    from app.engine.manager import ENGINE
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=100, company_name="Контора")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_send_target(s, tid, 0)   # без лимита — чтобы считать охват честно
        # менеджер A (владелец, tg=100) и менеджер B (tg=200)
        accA = await repo.add_account(s, tid, Platform.telegram, "+70000000001",
                                      is_source=True, manager_tg_id=100)
        accB = await repo.add_account(s, tid, Platform.telegram, "+70000000002",
                                      manager_tg_id=200)
        await repo.set_account_status(s, accA.id, AccountStatus.active)
        await repo.set_account_status(s, accB.id, AccountStatus.active)
        A, B = accA.id, accB.id
        for i in range(2):
            await repo.add_group(s, tid, Platform.telegram, f"-A{i}", f"чат A{i}", account_id=A)
        for i in range(2):
            await repo.add_group(s, tid, Platform.telegram, f"-B{i}", f"чат B{i}", account_id=B)

    fwA, fwB = FakeWorker(), FakeWorker()
    ENGINE._tg_workers[A] = fwA; ENGINE._acc_tenant[A] = tid
    ENGINE._tg_workers[B] = fwB; ENGINE._acc_tenant[B] = tid

    async def run(mid, text="#заявка нужна техника сегодня 89261112233"):
        fwA.sent.clear(); fwB.sent.clear()
        ENGINE._recent_msgs.clear(); ENGINE._req_chats.clear(); ENGINE._cursors.clear()
        ENGINE._last_dispatch = None
        # заявка пришла на аккаунт-источник менеджера A
        await ENGINE.handle_request(tid, chat_id=-1, message_id=mid, text=text, source_account_id=A)
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        return set(fwA.sent), set(fwB.sent)

    # ── ВЫКЛ (по умолчанию): заявка A → только чаты A ──
    async with get_session() as s:
        check("по умолчанию broadcast_all выключен", not await repo.get_broadcast_all(s, tid))
    sa, sb = await run(1)
    check("ВЫКЛ: чаты A получили заявку", sa == {"-A0", "-A1"})
    check("ВЫКЛ: чаты B менеджера B НЕ получили (per-manager)", sb == set())

    # ── ВКЛ: заявка A → чаты ВСЕХ менеджеров ──
    async with get_session() as s:
        await repo.set_broadcast_all(s, tid, True)
    sa, sb = await run(2)
    check("ВКЛ: чаты A получили", sa == {"-A0", "-A1"})
    check("ВКЛ: чаты B ТОЖЕ получили (макс. охват)", sb == {"-B0", "-B1"})

    # ── обратно ВЫКЛ ──
    async with get_session() as s:
        await repo.set_broadcast_all(s, tid, False)
    sa, sb = await run(3)
    check("снова ВЫКЛ: B опять НЕ получают", sb == set())

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
