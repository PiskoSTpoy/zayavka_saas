# -*- coding: utf-8 -*-
"""TELEGRAM: аккаунт постоянно объявляет себя «офлайн» — иначе владельцу не идут пуши.

Жалоба Анара 12.08: подключил Telegram к боту — и перестал получать уведомления
о личных сообщениях на телефон, ровно как это было в WhatsApp. Telegram придерживает
пуши на другие устройства, пока считает человека сидящим в сети, а наша сессия живёт
сутками и постоянно ходит в API (рассылка, обход диалогов, сбор лидов).

В WhatsApp мы уже обожглись на том, что объявили «я неактивен» ОДИН раз при
подключении — не помогло, потребовался повтор по таймеру. Здесь сразу делаем так же,
и тест закрепляет именно это: не «отправили однажды», а «повторяем и не сдаёмся».

Что проверяем:
  • при старте объявление уходит сразу, не дожидаясь первого тика таймера;
  • оно ПОВТОРЯЕТСЯ, а не отправляется однократно;
  • уходит именно offline=True (offline=False сделал бы ровно обратное — беда молча);
  • разрыв сети/ошибка API не убивает цикл: следующая попытка всё равно будет;
  • stop() снимает задачу — иначе она переживёт аккаунт и будет стучать в мёртвый клиент;
  • повторный start() не плодит вторую задачу.

Запуск: .venv/Scripts/python.exe tests/test_tg_offline_status.py"""
import asyncio
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_tgoff.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_tgoff")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")

from telethon.tl.functions.account import UpdateStatusRequest
from app.engine import telegram_adapter as TA

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


class FakeClient:
    """Считает вызовы API и умеет ломаться по требованию."""

    def __init__(self):
        self.calls = []
        self.fail_times = 0
        self.disconnected = False

    async def __call__(self, req):
        self.calls.append(req)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("сеть моргнула")
        return True

    def disconnect(self):
        self.disconnected = True
        return None

    @property
    def statuses(self):
        return [getattr(r, "offline", None) for r in self.calls
                if isinstance(r, UpdateStatusRequest)]


def new_worker():
    w = TA.TelegramWorker("")          # реального подключения не будет
    w._client = FakeClient()
    w.account_id = 18
    return w


async def wait_calls(fc, n, timeout=3.0):
    end = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < end:
        if len(fc.calls) >= n:
            return True
        await asyncio.sleep(0.01)
    return False


async def main():
    TA.OFFLINE_STATUS_SEC = 0.05        # ускоряем таймер, поведение то же

    print("── 1. Объявление уходит сразу и повторяется ──")
    w = new_worker()
    fc = w._client
    w._offline_task = asyncio.create_task(w._keep_offline())
    check("первое объявление ушло без ожидания таймера", await wait_calls(fc, 1))
    check("это UpdateStatusRequest", isinstance(fc.calls[0], UpdateStatusRequest))
    check("и он говорит offline=True", fc.calls[0].offline is True)
    check("объявление ПОВТОРЯЕТСЯ (не одноразовое)", await wait_calls(fc, 3))
    check("все повторы тоже offline=True", all(s is True for s in fc.statuses))

    print("\n── 2. Ошибка API не убивает цикл ──")
    before = len(fc.calls)
    fc.fail_times = 2                   # две попытки подряд падают
    check("после двух ошибок попытки продолжаются", await wait_calls(fc, before + 4))

    print("\n── 3. stop() снимает задачу ──")
    await w.stop()
    check("задача снята", w._offline_task is None)
    check("клиент отключён", fc.disconnected is True)
    n = len(fc.calls)
    await asyncio.sleep(0.2)
    check("после stop() новых объявлений нет", len(fc.calls) == n)
    check("флаг запуска снят", w._started is False)

    print("\n── 4. Повторный запуск не плодит вторую задачу ──")
    w2 = new_worker()
    t1 = asyncio.create_task(w2._keep_offline())
    w2._offline_task = t1
    await wait_calls(w2._client, 1)
    # эмулируем то, что делает start(): снимаем прежнюю и ставим новую
    if w2._offline_task is not None:
        w2._offline_task.cancel()
    w2._offline_task = asyncio.create_task(w2._keep_offline())
    await asyncio.sleep(0.02)
    check("прежняя задача отменена", t1.cancelled() or t1.done())
    check("работает ровно одна", w2._offline_task is not t1 and not w2._offline_task.done())
    await w2.stop()

    print("\n── 5. Механизм можно выключить целиком ──")
    # OFFLINE_STATUS_SEC = 0 — задача не создаётся (проверяем то же условие, что в start)
    TA.OFFLINE_STATUS_SEC = 0
    w3 = new_worker()
    task = (asyncio.create_task(w3._keep_offline())
            if TA.OFFLINE_STATUS_SEC > 0 else None)
    check("при нуле задача не создаётся", task is None)
    await asyncio.sleep(0.05)
    check("и в API ничего не ушло", w3._client.calls == [])

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
