# -*- coding: utf-8 -*-
"""ПОРОГ АКТИВНОСТИ КОНТАКТА (просьба владельца 18.08).

В базе одной конторы 2315 контактов, и разбивка по активности такая:
    1 сообщение  — 1143 человека
    2-4          —  661
    5-9          —  277
    10+          —  234
Больше половины написали в чат РОВНО ОДИН РАЗ — случайные прохожие. Владелец
посмотрел на разбивку и сказал про строку «10+ — вот давай им рассылать».

Смысл двойной:
  • качество аудитории: 10+ сообщений пишут работающие диспетчеры и владельцы
    техники, а не случайные люди;
  • объём: 234 вместо 2534 — в десять раз меньше холодных сообщений, а значит
    меньше шансов упереться в ограничение мессенджера (в тот день Telegram
    останавливал рассылку FloodWait'ом после первых сообщений).

Проверяем:
  1. Порог сохраняется и читается, на контору отдельно.
  2. 0 (по умолчанию) — прежнее поведение, шлём всем.
  3. Порог реально отсекает малоактивных и оставляет активных.
  4. Второе касание порогом НЕ режется: тем людям мы уже писали, они прошли
     отбор в прошлый раз.
  5. Соседняя контора чужой порог не наследует.

Запуск: .venv/Scripts/python.exe tests/test_lead_min_activity.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///" + str(ROOT / "data" / "test_minact.db")
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_minact")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_minact.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus
from app.engine.manager import ENGINE

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print("  [OK] " + name)
    else:
        fail += 1
        print("  [FAIL] " + name)


class Sender:
    def __init__(self):
        self.started = self._started = True
        self.sent = []

    async def fetch_senders(self, *a, **kw):
        return []

    async def list_groups(self):
        return []

    async def send_dm(self, peer, text):
        self.sent.append(peer)
        return True

    async def stop(self):
        self.started = False


async def setup_tenant(name, owner, phone_suffix):
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=owner, company_name=name)
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_client_bot(s, tid, "1:AAA", f"bot{owner}")
        acc = await repo.add_account(s, tid, Platform.telegram, f"+7900000{phone_suffix}")
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        await repo.set_lead_sender(s, Platform.telegram, acc.id)
        await repo.set_lead_daily_cap(s, tid, 500)
        return tid, acc.id


async def main():
    await init_db()
    ENGINE.LEAD_DM_PAUSE = (0, 0)

    tid, acc_id = await setup_tenant("Порог", 9100, "11")

    # Как в бою: много одноразовых и немного активных.
    async with get_session() as s:
        for i in range(20):
            await repo.upsert_max_lead(s, tid, f"one{i}", f"Прохожий {i}", "c",
                                       "Краны", "привет", 1,
                                       platform=Platform.telegram, username=f"one{i}")
        for i in range(5):
            await repo.upsert_max_lead(s, tid, f"act{i}", f"Диспетчер {i}", "c",
                                       "Краны", "нужен манипулятор", 15,
                                       platform=Platform.telegram, username=f"act{i}")
        for i in range(3):
            await repo.upsert_max_lead(s, tid, f"mid{i}", f"Средний {i}", "c",
                                       "Краны", "текст", 4,
                                       platform=Platform.telegram, username=f"mid{i}")

    print("-- 1. По умолчанию порога нет — шлём всем (прежнее поведение) --")
    async with get_session() as s:
        cur = await repo.get_lead_min_msgs(s, tid)
    check("порог по умолчанию 0", cur == 0)

    w = Sender()
    ENGINE._tg_workers[acc_id] = w
    ENGINE._acc_tenant[acc_id] = tid
    res = await ENGINE.max_run_lead_pipeline(tid)
    check("без порога ушло всем 28 (20 + 5 + 3)", res.get("offers_sent") == 28)

    print("\n-- 2. Порог 10+: только активные --")
    tid2, acc2 = await setup_tenant("Порог-2", 9200, "22")
    async with get_session() as s:
        await repo.set_lead_min_msgs(s, tid2, 10)
        got = await repo.get_lead_min_msgs(s, tid2)
        for i in range(20):
            await repo.upsert_max_lead(s, tid2, f"b_one{i}", f"Прохожий {i}", "c",
                                       "Краны", "привет", 1,
                                       platform=Platform.telegram, username=f"b_one{i}")
        for i in range(5):
            await repo.upsert_max_lead(s, tid2, f"b_act{i}", f"Диспетчер {i}", "c",
                                       "Краны", "нужен манипулятор", 15,
                                       platform=Platform.telegram, username=f"b_act{i}")
        for i in range(3):
            await repo.upsert_max_lead(s, tid2, f"b_mid{i}", f"Средний {i}", "c",
                                       "Краны", "текст", 4,
                                       platform=Platform.telegram, username=f"b_mid{i}")
    check("порог сохранился (10)", got == 10)

    w2 = Sender()
    ENGINE._tg_workers[acc2] = w2
    ENGINE._acc_tenant[acc2] = tid2
    # отправителя переопределяем на аккаунт этой конторы
    async with get_session() as s:
        await repo.set_lead_sender(s, Platform.telegram, acc2)
    res2 = await ENGINE.max_run_lead_pipeline(tid2)
    check("ушло РОВНО 5 активных (10+), а не 28", res2.get("offers_sent") == 5)
    check("одноразовым (1 сообщение) не писали",
          not any("b_one" in p for p in w2.sent))
    check("средним (4 сообщения) тоже не писали — порог именно 10",
          not any("b_mid" in p for p in w2.sent))
    check("всем активным написали", sum(1 for p in w2.sent if "b_act" in p) == 5)

    print("\n-- 3. Порог на контору: соседняя его не наследует --")
    async with get_session() as s:
        neighbour = await repo.get_lead_min_msgs(s, tid)
    check("у первой конторы по-прежнему 0 (порог не расползся)", neighbour == 0)

    print("\n-- 4. Второе касание порогом НЕ режется --")
    # Тем, кому уже писали, порог применять нельзя: они прошли отбор раньше,
    # и напоминание должно уходить независимо от их активности.
    import inspect
    src = inspect.getsource(ENGINE._max_run_lead_pipeline)
    check("в фильтре есть исключение для second_ids",
          "l.id in second_ids" in src)

    print("\n-- 5. Порог можно снять обратно --")
    async with get_session() as s:
        await repo.set_lead_min_msgs(s, tid2, 0)
        back = await repo.get_lead_min_msgs(s, tid2)
    check("порог снят (0 = слать всем)", back == 0)

    await dispose()
    print("\nИТОГ: OK=%d FAIL=%d" % (ok, fail))
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
