# -*- coding: utf-8 -*-
"""Лимит send_per_request — НА КАЖДЫЙ АККАУНТ (мессенджер): 3 группы на аккаунт,
3 аккаунта → до 9 сообщений на заявку. Общие группы дедупятся между аккаунтами
(одна группа не получает заявку дважды). Рандомный режим (smart_routing=False) —
без привязки к категориям. Запуск: .venv/Scripts/python.exe tests/test_global_cap.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_gcap.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_gcap")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_p = ROOT / "data" / "test_gcap.db"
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
        t = await repo.create_tenant(s, owner_tg_id=77, company_name="Пер-аккаунт")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_send_target(s, tid, 3)          # 3 на аккаунт
        # smart_routing по умолчанию False (рандом) — категории не выделяем
        check("режим по умолчанию рандомный", not await repo.get_smart_routing(s, tid))
        accs = []
        for i in range(3):
            a = await repo.add_account(s, tid, Platform.telegram, f"+7000000010{i}",
                                       is_source=(i == 0))
            await repo.set_account_status(s, a.id, AccountStatus.active)
            accs.append(a.id)
        # у каждого аккаунта 5 СВОИХ уникальных групп
        for ai, aid in enumerate(accs):
            for j in range(5):
                await repo.add_group(s, tid, Platform.telegram, f"-A{ai}_{j}", f"чат {ai}-{j}", account_id=aid)

    fws = {}
    for aid in accs:
        fw = FakeWorker(); fws[aid] = fw
        ENGINE._tg_workers[aid] = fw; ENGINE._acc_tenant[aid] = tid

    ENGINE._recent_msgs.clear(); ENGINE._req_chats.clear(); ENGINE._cursors.clear()
    ENGINE._last_dispatch = None
    await ENGINE.handle_request(tid, chat_id=-1, message_id=1,
                                text="#заявка нужен трал 20т сегодня 89261112233",
                                source_account_id=accs[0])
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch

    per_acc = {aid: [g for g in fws[aid].sent] for aid in accs}
    total = [g for aid in accs for g in per_acc[aid]]
    for aid in accs:
        print(f"   аккаунт {aid}: {len(per_acc[aid])} чат(ов)")
    print(f"   всего: {len(total)}")

    check("каждый аккаунт разослал РОВНО 3 (лимит на аккаунт)",
          all(len(per_acc[aid]) == 3 for aid in accs))
    check("всего 9 (3 аккаунта × 3), а не 3 общих", len(total) == 9)
    check("нет дублей", len(total) == len(set(total)))

    # ── общая группа между аккаунтами уходит ОДИН раз (дедуп) ──
    async with get_session() as s:
        for aid in accs:
            await repo.add_group(s, tid, Platform.telegram, "-SHARED", "Общая", account_id=aid)
    for aid in accs: fws[aid].sent.clear()
    ENGINE._recent_msgs.clear(); ENGINE._req_chats.clear(); ENGINE._cursors.clear()
    ENGINE._last_dispatch = None
    await ENGINE.handle_request(tid, chat_id=-1, message_id=2,
                                text="#заявка манипулятор срочно 89261112244",
                                source_account_id=accs[0])
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    total2 = [g for aid in accs for g in fws[aid].sent]
    check("общая группа доставлена не более одного раза",
          total2.count("-SHARED") <= 1)

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
