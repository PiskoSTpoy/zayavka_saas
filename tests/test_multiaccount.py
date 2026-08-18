# -*- coding: utf-8 -*-
"""МУЛЬТИАККАУНТ: у каждого аккаунта СВОИ группы; общие группы (где сидят оба)
получают сообщение ОДИН раз (дедуп между аккаунтами) → охват = максимум РАЗНЫХ групп.
Запуск: .venv/Scripts/python.exe tests/test_multiaccount.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_multi.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_multiaccount")  # изоляция дедупа/курсоров
# Изоляция прогона: остатки дедупа/курсоров от прошлого запуска заставляли
# считать свежие заявки дублями — тест падал «через раз» и маскировал регрессии.
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_multi.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus
from app.engine.manager import ENGINE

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
        self.sent.append(list(group_ids))
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids)}
    async def stop(self):
        self.started = self._started = False


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=11, company_name="ДваАккаунта")
        tid = t.id
        await repo.activate_subscription(s, t.id, days=30)  # тест = платящий клиент
        accA = await repo.add_account(s, tid, Platform.telegram, "+70000000010", is_source=True)
        await repo.set_account_status(s, accA.id, AccountStatus.active)
        accB = await repo.add_account(s, tid, Platform.telegram, "+70000000011")
        await repo.set_account_status(s, accB.id, AccountStatus.active)
        A, B = accA.id, accB.id
        # у A: 10 своих + 5 общих; у B: 10 своих + те же 5 общих (свои строки с account_id=B)
        uniqA = [f"-A{i}" for i in range(10)]
        uniqB = [f"-B{i}" for i in range(10)]
        shared = [f"-S{i}" for i in range(5)]
        for g in uniqA:  await repo.add_group(s, tid, Platform.telegram, g, f"Самосвалы A {g}", account_id=A)
        for g in shared: await repo.add_group(s, tid, Platform.telegram, g, f"Общая {g}", account_id=A)
        for g in uniqB:  await repo.add_group(s, tid, Platform.telegram, g, f"Самосвалы B {g}", account_id=B)
        for g in shared: await repo.add_group(s, tid, Platform.telegram, g, f"Общая {g}", account_id=B)
        # Этот тест про ДЕДУП и ОХВАТ, а не про лимит. send_per_request — теперь
        # ГЛОБАЛЬНЫЙ потолок (всего N чатов на заявку), а дефолт 20 < 25 групп обрезал
        # бы охват. Ставим 0 = «во все подходящие», чтобы проверять именно дедуп.
        await repo.set_send_target(s, tid, 0)

    fwA, fwB = FakeWorker(), FakeWorker()
    ENGINE._tg_workers[A] = fwA; ENGINE._acc_tenant[A] = tid
    ENGINE._tg_workers[B] = fwB; ENGINE._acc_tenant[B] = tid

    ENGINE._last_dispatch = None
    await ENGINE.handle_request(tid, chat_id=-1, message_id=1,
                                text="#заявка нужен самосвал 20т завтра 89261112233")
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch

    setA = set(g for batch in fwA.sent for g in batch)
    setB = set(g for batch in fwB.sent for g in batch)
    print(f"   аккаунт A разослал в {len(setA)} групп, аккаунт B в {len(setB)}")

    check("оба аккаунта что-то разослали", setA and setB)
    check("НЕТ пересечения адресатов (общие ушли ОДИН раз)", not (setA & setB))
    all_unique = set(uniqA) | set(uniqB) | set(shared)
    check("охвачены ВСЕ разные группы (10+10+5=25)", (setA | setB) == all_unique)
    check("каждая общая группа доставлена РОВНО один раз",
          all((g in setA) ^ (g in setB) for g in shared))
    check("свои группы A ушли с аккаунта A", set(uniqA) <= setA)
    check("свои группы B ушли с аккаунта B", set(uniqB) <= setB)
    total_msgs = sum(len(b) for b in fwA.sent) + sum(len(b) for b in fwB.sent)
    check("всего отправок = 25 (без дублей), а не 30", total_msgs == 25)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
