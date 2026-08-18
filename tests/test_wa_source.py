# -*- coding: utf-8 -*-
"""WhatsApp как источник заявок: jid-источники, доставка в воркер, разбор входящих.
Запуск: .venv/Scripts/python.exe tests/test_wa_source.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_wasrc.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_wasrc")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
for _f in ("test_wasrc.db",):
    p = ROOT / "data" / _f
    if p.exists():
        p.unlink()

from app.db import init_db, get_session
from app import repo
from app.models import Platform, AccountStatus

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


async def main():
    await init_db()
    from app.engine.manager import ENGINE

    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=1, company_name="Тест")
        tid = t.id
        await repo.activate_subscription(s, tid, days=0)  # подписка активна (иначе рассылки нет)
        acc = await repo.add_account(s, tid, Platform.whatsapp, "+70000000000")
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        # источник WhatsApp — jid группы (строка, НЕ число)
        await repo.set_source(s, tid, Platform.whatsapp, "12345-67@g.us", "Незакрытые заявки")

    # ── _wa_source_ids отдаёт jid-строки (обычный _source_ids их бы отфильтровал) ──
    wa_src = await ENGINE._wa_source_ids(tid)
    check("WA-источник = jid-строка", wa_src == ["12345-67@g.us"])
    int_src = await ENGINE._source_ids(tid, Platform.whatsapp)
    check("обычный _source_ids не парсит jid как число", int_src == [])

    # ── фейковый WA-воркер: ловит set_sources и отдаёт входящие ──
    class _FakeWa:
        def __init__(self):
            self.sources = None
            self.queue = []
            self.started = True   # _tenant_workers_all берёт только «живые» воркеры
        def set_sources(self, ids):
            self.sources = list(ids)
        async def pop_incoming(self):
            q, self.queue = self.queue, []
            return q

    fake = _FakeWa()
    ENGINE._wa_workers[aid] = fake
    ENGINE._acc_tenant[aid] = tid

    # ── update_sources пушит jid в WA-воркер источника ──
    async with get_session() as s:
        a = (await repo.list_accounts(s, tid, Platform.whatsapp))[0]
        a.is_source = True
    await ENGINE.update_sources(tid)
    check("update_sources передал jid источника в WA-воркер",
          fake.sources == ["12345-67@g.us"])

    # ── handle_request на WA-заявку → рассылка (перехватываем _dispatch) ──
    seen = {}
    async def _fake_dispatch(tenant_id, res, plans, counts, chat_id=0, message_id=0, **kw):
        seen["kind"] = res.kind
        seen["text"] = res.clean_text
    ENGINE._dispatch = _fake_dispatch
    # заявке нужны получатели, иначе plans пуст и dispatch не зовётся — добавим группу
    async with get_session() as s:
        await repo.add_group(s, tid, Platform.whatsapp, "999@g.us", "Спецтех", account_id=aid)
    # сообщение из очереди источника
    await ENGINE.handle_request(tid, "12345-67@g.us", "wamsg1", "#заявка нужен манипулятор")
    await asyncio.sleep(0.1)  # _dispatch спавнится задачей — даём ей выполниться
    check("WA-заявка распознана и ушла в рассылку",
          seen.get("kind") == "Заявка" and "манипулятор" in (seen.get("text") or ""))

    # ── сообщение БЕЗ тега — не заявка ──
    seen.clear()
    await ENGINE.handle_request(tid, "12345-67@g.us", "wamsg2", "просто болтовня без тега")
    check("без тега #заявка WA-сообщение не рассылается", not seen)

    # ── дубль (тот же текст <5 мин) не рассылается второй раз ──
    seen.clear()
    await ENGINE.handle_request(tid, "12345-67@g.us", "wamsg3", "#заявка нужен манипулятор")
    check("повтор той же WA-заявки отбит дедупом", not seen)

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
