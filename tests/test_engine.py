# -*- coding: utf-8 -*-
"""Интеграционный тест движка: route → select → broadcast через фейковый воркер.
Проверяет полный цикл handle_request с реальной БД, без живого Telegram.
Запуск: .venv/Scripts/python.exe tests/test_engine.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_engine.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_engine")  # изоляция дедупа/курсоров
# Изоляция прогона: остатки дедупа/курсоров от прошлого запуска заставляли
# считать свежие заявки дублями — тест падал «через раз» и маскировал регрессии.
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")

_dbf = ROOT / "data" / "test_engine.db"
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
    """Подделка воркера (TG/MAX): запоминает, что и куда рассылали."""
    def __init__(self, kind="tg"):
        self._started = True   # TelegramWorker проверяет _started
        self.started = True    # MaxAccount проверяет started
        self.kind = kind
        self.sent = []  # (text, [group_ids])
    async def broadcast(self, text, group_ids, delay=(0, 0)):
        self.sent.append((text, list(group_ids)))
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids)}
    async def list_groups(self):
        return []
    async def stop(self):
        self._started = self.started = False


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=999, company_name="ТестКонтора")
        tid = t.id
        await repo.activate_subscription(s, t.id, days=30)  # тест = платящий клиент
        acc = await repo.add_account(s, tid, Platform.telegram, "+79990000000", is_source=True)
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        cat = await repo.add_category(s, tid, "Манипулятор", ["манипулятор", "кму"])
        # 3 профильные группы манипулятора + 5 общих + 1 свободная
        for i in range(3):
            await repo.add_group(s, tid, Platform.telegram, f"mani{i}", category_id=cat.id)
        for i in range(5):
            await repo.add_group(s, tid, Platform.telegram, f"common{i}")
        await repo.add_group(s, tid, Platform.telegram, "free0", is_free_tech=True)
        # MAX-аккаунт + MAX-группы (профильные манипулятора + общие)
        macc = await repo.add_account(s, tid, Platform.max, "+79991111111", is_source=True)
        await repo.set_account_status(s, macc.id, AccountStatus.active)
        maid = macc.id
        for i in range(2):
            await repo.add_group(s, tid, Platform.max, f"mxmani{i}", category_id=cat.id)
        for i in range(3):
            await repo.add_group(s, tid, Platform.max, f"mxcommon{i}")
        # WhatsApp-аккаунт + WA-группы
        wacc = await repo.add_account(s, tid, Platform.whatsapp, "+79992222222")
        await repo.set_account_status(s, wacc.id, AccountStatus.active)
        waid = wacc.id
        for i in range(2):
            await repo.add_group(s, tid, Platform.whatsapp, f"wamani{i}@g.us", category_id=cat.id)
        for i in range(3):
            await repo.add_group(s, tid, Platform.whatsapp, f"wacommon{i}@g.us")

    # подсовываем фейковые воркеры (TG, MAX, WA) в движок
    fw = FakeWorker("tg")
    ENGINE._tg_workers[aid] = fw
    ENGINE._acc_tenant[aid] = tid
    fmx = FakeWorker("max")
    ENGINE._max_workers[maid] = fmx
    ENGINE._acc_tenant[maid] = tid
    fwa = FakeWorker("wa")
    ENGINE._wa_workers[waid] = fwa
    ENGINE._acc_tenant[waid] = tid

    # Рассылка теперь фоновая (параллельные каналы, как Аркона) — дожидаемся задачи.
    async def fire(**kw):
        ENGINE._last_dispatch = None
        await ENGINE.handle_request(tid, chat_id=-100, **kw)
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch

    # 1) обычная заявka с манипулятором
    await fire(message_id=1, text="Нужен манипулятор 10т завтра #заявка")
    check("заявка вызвала рассылку TG", len(fw.sent) == 1)
    if fw.sent:
        text, gids = fw.sent[0]
        check("тег убран из текста", "#" not in text)
        check("профильные манипулятора вошли (TG)", {"mani0", "mani1", "mani2"} <= set(gids))
        check("свободный-чат НЕ в обычной рассылке", "free0" not in gids)
    check("заявка вызвала рассылку MAX", len(fmx.sent) == 1)
    if fmx.sent:
        _, mgids = fmx.sent[0]
        check("профильные манипулятора вошли (MAX)", {"mxmani0", "mxmani1"} <= set(mgids))
    check("заявка вызвала рассылку WhatsApp", len(fwa.sent) == 1)
    if fwa.sent:
        _, wgids = fwa.sent[0]
        check("профильные манипулятора вошли (WA)", {"wamani0@g.us", "wamani1@g.us"} <= set(wgids))

    # 2) сообщение без тега — рассылки быть не должно
    await fire(message_id=2, text="просто болтовня без тега")
    check("без тега рассылки нет", len(fw.sent) == 1)

    # 3) свободная техника → только free-чаты
    await fire(message_id=3, text="Свободен манипулятор #свободнаятехника")
    check("свободная техника вызвала рассылку", len(fw.sent) == 2)
    if len(fw.sent) == 2:
        _, gids_free = fw.sent[1]
        check("свободная → только free-чаты", set(gids_free) == {"free0"})

    # 4) дедуп: одно и то же message_id дважды → рассылка один раз
    before = len(fw.sent)
    await fire(message_id=777, text="манипулятор срочно #заявка")
    after_first = len(fw.sent)
    await fire(message_id=777, text="манипулятор срочно #заявка")
    after_second = len(fw.sent)
    check("дубль msg_id: первый раз разослал", after_first == before + 1)
    check("дубль msg_id: второй раз пропущен", after_second == after_first)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
