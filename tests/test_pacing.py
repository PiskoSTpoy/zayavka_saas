# -*- coding: utf-8 -*-
"""Тест анти-бан пейсинга: пауза после каждых N групп (разбивка рассылки на пачки).
Запуск: .venv/Scripts/python.exe tests/test_pacing.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_pacing.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_pacing")  # изоляция дедупа/курсоров
# Изоляция прогона: остатки дедупа/курсоров от прошлого запуска заставляли
# считать свежие заявки дублями — тест падал «через раз» и маскировал регрессии.
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_pacing.db"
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
        t = await repo.create_tenant(s, owner_tg_id=99, company_name="Пейсинг")
        tid = t.id
        await repo.activate_subscription(s, t.id, days=30)  # тест = платящий клиент
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000000099", is_source=True)
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        for i in range(12):
            await repo.add_group(s, tid, Platform.telegram, f"g{i}", "Самосвалы", account_id=aid)

    # настройка по умолчанию — без пауз
    async with get_session() as s:
        bs, pm = await repo.get_send_pacing(s, tid)
    check("по умолчанию пейсинг выключен (0,0)", bs == 0 and pm == 0)

    fw = FakeWorker()
    ENGINE._tg_workers[aid] = fw; ENGINE._acc_tenant[aid] = tid

    _n = [0]
    async def fire():
        _n[0] += 1
        ENGINE._last_dispatch = None
        await ENGINE.handle_request(tid, chat_id=-1, message_id=_n[0],
                                    text=f"#заявка нужен самосвал заявка №{_n[0]} тел 8926111{_n[0]:04d}")
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch

    # 1) без пейсинга → одна отправка списком
    await fire()
    check("без пауз: одна отправка (все группы разом)", len(fw.sent) == 1 and len(fw.sent[0]) == 12)

    # 2) пачка 5, пауза 0 (без сна) → 3 пачки: 5+5+2
    fw.sent.clear()
    async with get_session() as s:
        await repo.set_send_pacing(s, tid, 5, 0)
        bs, pm = await repo.get_send_pacing(s, tid)
    check("настройка пачки сохранена (5, 0)", bs == 5 and pm == 0)
    await fire()
    sizes = [len(b) for b in fw.sent]
    check("рассылка разбита на пачки по 5 (5+5+2)", sizes == [5, 5, 2])
    check("суммарно ушли все 12 групп", sum(sizes) == 12)

    # 3) выключили обратно → снова одна отправка
    fw.sent.clear()
    async with get_session() as s:
        await repo.set_send_pacing(s, tid, 0, 0)
    await fire()
    check("выключение пауз: снова одна отправка", len(fw.sent) == 1)

    # 4) настройка «групп на заявку»
    async with get_session() as s:
        t0 = await repo.get_send_target(s, tid)
    check("target по умолчанию = 20", t0 == 20)
    fw.sent.clear()
    async with get_session() as s:
        await repo.set_send_target(s, tid, 5)
    await fire()
    check("target=5: ушло ровно 5 групп из 12", len(fw.sent[0]) == 5)
    fw.sent.clear()
    async with get_session() as s:
        await repo.set_send_target(s, tid, 0)  # 0 = все
    await fire()
    check("target=0 (все): ушли все 12 групп", len(fw.sent[0]) == 12)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
