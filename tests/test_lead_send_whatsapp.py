# -*- coding: utf-8 -*-
"""ПРОСЬБА 17.08: WhatsApp подключён к рассылке лидам + пауза стала per-tenant.

До этого правки send_dm существовал только у MAX и Telegram — WhatsApp собирал
лидов (fetch_senders), но написать им автоматика не могла НИКАК: не было ни
метода на адаптере, ни выбора WA-отправителя в _max_run_lead_pipeline.

Второе: пауза между холодными сообщениями (ENGINE.LEAD_DM_PAUSE) была ГЛОБАЛЬНОЙ
константой (30, 90) на весь процесс. Просьба ускорить темп ОДНОМУ кабинету до
15-30с не должна тихо разогнать чужую контору (Аркону) — сделано per-tenant
через repo.get/set_lead_dm_pause, с обратной совместимостью: если тест (или
код) явно переопределил ENGINE.LEAD_DM_PAUSE мимо дефолта класса — это уважается
как раньше, в БД не лезем (иначе сломались бы test_lead_digest.py и др.).

Запуск: .venv/Scripts/python.exe tests/test_lead_send_whatsapp.py"""
import asyncio, os, sys, pathlib, time
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_wasend.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_wasend")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_wasend.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus
from app.engine.manager import ENGINE
from app.engine import wa_adapter

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class FakeSender:
    def __init__(self):
        self.started = self._started = True
        self.sent = []
    async def fetch_senders(self, *a, **kw): return []
    async def list_groups(self): return []
    async def send_dm(self, peer, text):
        self.sent.append((peer, text))
        return True
    async def stop(self): self.started = self._started = False


class FakeWorkerHTTP:
    """Имитация Node-воркера WhatsApp для юнит-теста send_dm() отдельно от
    остального пайплайна — проверяем именно то, что реально уходит по HTTP."""
    def __init__(self, ok=True, ok_count=1):
        self.posts = []
        self.gets = []
        self._ok = ok
        self._ok_count = ok_count
        self._batch_id = "b_test_1"
    async def post(self, path, payload):
        self.posts.append((path, payload))
        if not self._ok:
            return {"error": "whatsapp offline"}
        return {"accepted": True, "total": len(payload.get("group_ids", [])),
                "batch_id": self._batch_id}
    async def get(self, path, params):
        self.gets.append((path, params))
        return {"done": True, "ok": self._ok_count, "error": 0, "total": 1, "failed": [], "sent": []}


async def setup(tenant_name="WAрассылка", n=1):
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=8900 + n, company_name=tenant_name)
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_client_bot(s, tid, "1:AAA", f"wasend_bot{n}")
        a_wa = await repo.add_account(s, tid, Platform.whatsapp, f"+7100000{8900+n*2}")
        await repo.set_account_status(s, a_wa.id, AccountStatus.active)
        await repo.set_lead_outreach_account_id(s, tid, a_wa.id)
        await repo.set_lead_sender(s, Platform.whatsapp, a_wa.id)
        await repo.set_lead_daily_cap(s, tid, 50)
        return tid, a_wa.id


async def main():
    await init_db()

    print("── 1. wa_adapter.send_dm: реальный HTTP-контракт с воркером ──")
    acc = wa_adapter.WaAccount(account_id=777)
    fake_http = FakeWorkerHTTP(ok=True, ok_count=1)
    wa_adapter.WORKER = fake_http
    result = await acc.send_dm("79995551234@s.whatsapp.net", "привет тест")
    check("send_dm вернул True", result is True)
    check("POST ушёл на /send", fake_http.posts[0][0] == "/send")
    check("group_ids содержит РОВНО одного личного получателя (не группу)",
          fake_http.posts[0][1]["group_ids"] == ["79995551234@s.whatsapp.net"])
    check("текст ушёл как есть", fake_http.posts[0][1]["text"] == "привет тест")
    check("статус опрошен через /send_status", fake_http.gets[0][0] == "/send_status")

    print("\n── 2. wa_adapter.send_dm: воркер офлайн — честный False, не исключение ──")
    fake_http2 = FakeWorkerHTTP(ok=False)
    wa_adapter.WORKER = fake_http2
    result2 = await acc.send_dm("79995551234@s.whatsapp.net", "текст")
    check("офлайн-воркер -> False, не падение", result2 is False)

    print("\n── 3. wa_adapter.send_dm: пустой peer не летит в HTTP вообще ──")
    fake_http3 = FakeWorkerHTTP(ok=True)
    wa_adapter.WORKER = fake_http3
    result3 = await acc.send_dm("", "текст")
    check("пустой peer -> False", result3 is False)
    check("HTTP не вызывался", fake_http3.posts == [])

    print("\n── 4. Пайплайн лидам реально пишет в WhatsApp (не только MAX/TG) ──")
    tid, wa_id = await setup()
    async with get_session() as s:
        for i in range(3):
            await repo.upsert_max_lead(
                s, tid, f"w{i}", f"WA-клиент {i}", "c", "Автокраны", "текст", 1,
                platform=Platform.whatsapp, username="",
            )
            # external_id для WhatsApp — ПОЛНЫЙ JID (участник группы, где
            # собирался лид), как реально кладёт worker.js. upsert_max_lead
            # хранит external_id как переданный "wN" — подменим на настоящий
            # формат JID напрямую, раз helper не принимает произвольный external_id.
    async with get_session() as s:
        from app.models import MaxLead
        from sqlalchemy import select
        rows = (await s.execute(select(MaxLead).where(MaxLead.tenant_id == tid))).scalars().all()
        for i, row in enumerate(rows):
            row.external_id = f"7900000{i}@s.whatsapp.net"
        await s.commit()

    wa_w = FakeSender()
    ENGINE._wa_workers[wa_id] = wa_w
    ENGINE._acc_tenant[wa_id] = tid
    ENGINE.LEAD_DM_PAUSE = (0, 0)          # для скорости теста — уважается как раньше

    res = await ENGINE.max_run_lead_pipeline(tid)
    check("ошибок нет", not res.get("error"))
    check("все три WhatsApp-лида получили сообщение", len(wa_w.sent) == 3)
    check("пишем по JID из external_id (телефон всегда есть)",
          all("@s.whatsapp.net" in str(p) for p, _ in wa_w.sent))
    check("в отчёте есть whatsapp", "whatsapp" in res.get("by_platform", {}))

    print("\n── 5. Повторный запуск не пишет тем же WhatsApp-лидам снова ──")
    before = len(wa_w.sent)
    await ENGINE.max_run_lead_pipeline(tid)
    check("повторных отправок нет", len(wa_w.sent) == before)

    print("\n── 6. Пауза между сообщениями — per-tenant, не глобальная ──")
    async with get_session() as s:
        default_pause = await repo.get_lead_dm_pause(s, 999999)   # тенант без своей настройки
    check("незаданный тенант получает старый дефолт 30-90с", default_pause == (30, 90))

    tid2, wa_id2 = await setup("WAрассылка-2", n=2)
    async with get_session() as s:
        await repo.set_lead_dm_pause(s, tid2, 15, 30)
        got = await repo.get_lead_dm_pause(s, tid2)
    check("своя пауза сохранилась (15, 30)", got == (15, 30))

    tid3, wa_id3 = await setup("WAрассылка-Аркона", n=3)
    async with get_session() as s:
        untouched = await repo.get_lead_dm_pause(s, tid3)
    check("СОСЕДНИЙ тенант (условная Аркона) паузу не унаследовал — "
          "по-прежнему 30-90с, а не 15-30", untouched == (30, 90))

    print("\n── 7. per-tenant пауза реально применяется в пайплайне (без переопределения ENGINE) ──")
    # ВАЖНО: здесь НЕ трогаем ENGINE.LEAD_DM_PAUSE — оставляем истинный дефолт
    # класса (30, 90), чтобы проверить именно ветку чтения из БД, а не тестовый
    # escape hatch. Тенанту прописана быстрая пауза (0, 0) через репозиторий —
    # пайплайн обязан пройти мгновенно, а не ждать реальных 30-90с × N лидов.
    tid4, wa_id4 = await setup("WAрассылка-БыстраяБД", n=4)
    async with get_session() as s:
        await repo.set_lead_dm_pause(s, tid4, 0, 0)
        for i in range(3):
            await repo.upsert_max_lead(s, tid4, f"fast{i}", f"Быстрый {i}", "c", "Краны",
                                       "т", 1, platform=Platform.whatsapp, username="")
        from app.models import MaxLead
        from sqlalchemy import select
        rows = (await s.execute(select(MaxLead).where(MaxLead.tenant_id == tid4))).scalars().all()
        for i, row in enumerate(rows):
            row.external_id = f"7911000{i}@s.whatsapp.net"
        await s.commit()
    wa_w4 = FakeSender()
    ENGINE._wa_workers[wa_id4] = wa_w4
    ENGINE._acc_tenant[wa_id4] = tid4
    # Блок 4 выше уже переопределил ENGINE.LEAD_DM_PAUSE=(0,0) как instance-
    # атрибут (тестовый escape hatch) — здесь снимаем переопределение, чтобы
    # реально проверить ветку чтения из БД, а не то, что escape hatch снова
    # сработал по инерции.
    del ENGINE.LEAD_DM_PAUSE
    check("ENGINE.LEAD_DM_PAUSE НЕ переопределён (проверяем именно ветку БД)",
          ENGINE.LEAD_DM_PAUSE == (30, 90))
    t0 = time.monotonic()
    res4 = await asyncio.wait_for(ENGINE.max_run_lead_pipeline(tid4), timeout=10)
    elapsed = time.monotonic() - t0
    check("пайплайн с per-tenant паузой (0,0) прошёл БЫСТРО (не ждал 30-90с реально)",
          elapsed < 5)
    check("все три лида всё равно ушли", len(wa_w4.sent) == 3)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
