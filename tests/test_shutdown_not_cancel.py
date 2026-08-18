# -*- coding: utf-8 -*-
"""ОСТАНОВКА ДВИЖКА — НЕ «ВЛАДЕЛЕЦ ОТМЕНИЛ РАССЫЛКУ».

Инцидент 13.08, 15:22. Деплой поставил data/stop.flag, движок 90 секунд ждал
идущие рассылки, не дождался (у конторы шла рассылка по 114 группам с паузами
30с — она идёт минут десять) и отменил задачу. Дальше сработал код, написанный
под кнопку «🛑 Отменить рассылку»: он ПОПЫТАЛСЯ ОТОЗВАТЬ уже доставленное.

Клиент получил:
    ⛔ Рассылку отменили — успели отправить 67 из 114 групп
      Telegram: 12 из 14
      WhatsApp: 55 из 100
    🗑 Удаление уже отправленного: удалено 12, не удалось 55

То есть настоящая заявка исчезла из 12 telegram-групп, а владелец конторы пришёл
спрашивать «а кто отменял?». Никто не отменял — перезапустился сервис.

Обе отмены приходят в задачу ОДНИМ И ТЕМ ЖЕ asyncio.CancelledError, поэтому
различать их можно только по метке, которую ставит cancel_dispatch.

Запуск: .venv/Scripts/python.exe tests/test_shutdown_not_cancel.py"""
import asyncio
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_shutcancel.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_shutcancel")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_dbf = ROOT / "data" / "test_shutcancel.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, dispose

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


class FakeWorker:
    """Канал, который умеет отзывать отправленное — и запоминает, звали ли его."""

    def __init__(s):
        s.deleted_calls = []

    async def delete_sent(s, refs):
        s.deleted_calls.append(list(refs))
        return {"deleted": len(refs), "failed": 0}


def make_progress(ENGINE, did, worker):
    """Рассылка, застигнутая на 67 из 114 — ровно как 13.08."""
    ENGINE._dispatch_progress[did] = {
        "total": 114, "delivered": 67,
        "by_ch": {"Telegram": [12, 14], "WhatsApp": [55, 100]},
        "sent": {"Telegram#12": {"worker": worker,
                                 "refs": [{"id": i} for i in range(12)]}},
    }


async def main():
    await init_db()
    from app.engine.manager import ENGINE

    print("── 1. Оборвала ОСТАНОВКА: ничего не удаляем ──")
    w = FakeWorker()
    said = []

    async def notify(t):
        said.append(t)

    make_progress(ENGINE, "d1", w)
    await ENGINE._report_cancelled(3, notify, "d1", by_owner=False)
    txt = said[0] if said else ""
    check("удаление доставленного НЕ вызывалось", w.deleted_calls == [])
    check("не написано «рассылку отменили»", "отменили" not in txt.lower())
    check("сказано, что это перезапуск сервиса", "перезапуск" in txt.lower())
    check("сказано прямо: отправленное на месте", "осталось на месте" in txt)
    check("нет блока про удаление", "🗑" not in txt)
    check("честно показано, сколько успели", "67 из 114" in txt)
    check("разбивка по каналам сохранена",
          "Telegram: 12 из 14" in txt and "WhatsApp: 55 из 100" in txt)
    check("названо число недополучивших групп", "47" in txt)
    check("подсказано, что делать", "ещё раз" in txt)
    check("обещано без дублей у тех, кто получил", "где её не было" in txt)

    print("\n── 2. Оборвал ВЛАДЕЛЕЦ кнопкой: отзываем, как и раньше ──")
    w2 = FakeWorker()
    said2 = []

    async def notify2(t):
        said2.append(t)

    make_progress(ENGINE, "d2", w2)
    await ENGINE._report_cancelled(3, notify2, "d2", by_owner=True)
    txt2 = said2[0] if said2 else ""
    check("удаление доставленного вызвано", len(w2.deleted_calls) == 1)
    check("отозваны все 12 ссылок", w2.deleted_calls and len(w2.deleted_calls[0]) == 12)
    check("текст прежний — «рассылку отменили»", "Рассылку отменили" in txt2)
    check("показан итог удаления", "удалено 12" in txt2)

    print("\n── 3. Метку ставит только кнопка владельца ──")
    # cancel_dispatch — единственное место, где известно, что отмену просит человек.
    loop_done = asyncio.Event()

    async def long_send():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            loop_done.set()
            raise

    task = asyncio.get_running_loop().create_task(long_send())
    ENGINE._active_dispatches["d3"] = (3, task)
    check("до нажатия метки нет", "d3" not in ENGINE._owner_cancelled)
    res = ENGINE.cancel_dispatch("d3", tenant_id=3)
    check("cancel_dispatch отчитался, что остановил", res is True)
    check("после нажатия метка есть", "d3" in ENGINE._owner_cancelled)
    await asyncio.wait([task], timeout=5)
    check("задача действительно отменена", task.cancelled())

    # Чужой тенант метку не ставит и рассылку не гасит.
    task2 = asyncio.get_running_loop().create_task(long_send())
    ENGINE._active_dispatches["d4"] = (3, task2)
    check("кнопкой из чужого кабинета не отменить",
          ENGINE.cancel_dispatch("d4", tenant_id=99) is False)
    check("и метка чужому не ставится", "d4" not in ENGINE._owner_cancelled)
    task2.cancel()
    await asyncio.wait([task2], timeout=5)

    print("\n── 4. Остановка движка метку НЕ ставит ──")
    # shutdown() зовёт task.cancel() напрямую, минуя cancel_dispatch, — значит
    # ветка by_owner=False. Если кто-то однажды приведёт shutdown к
    # cancel_dispatch «чтобы не дублировать код», удаление вернётся.
    src = (ROOT / "app" / "engine" / "manager.py").read_text(encoding="utf-8")
    shut = src[src.index("async def shutdown("):]
    shut = shut[:shut.index("\n    async def ")] if "\n    async def " in shut else shut
    check("shutdown не зовёт cancel_dispatch", "cancel_dispatch" not in shut)
    check("shutdown не трогает метку владельца", "_owner_cancelled" not in shut)
    check("метка снимается по завершении задачи",
          "self._owner_cancelled.discard(dispatch_id)" in src)

    ENGINE._dispatch_progress.clear()
    ENGINE._active_dispatches.clear()
    ENGINE._owner_cancelled.clear()
    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
