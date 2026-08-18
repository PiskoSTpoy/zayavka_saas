# -*- coding: utf-8 -*-
"""Флаг-файл штатной остановки (run.py::_watch_stop_flag) — просьба 04.08:

Единственным способом перезапустить движок для деплоя был Stop-Process -Force
(жёсткий TerminateProcess) — он один раз оборвал pymax ровно в момент записи
session.db на диск и превратил рабочую MAX-сессию (17 групп) в 4-байтовый
битый файл. data/stop.flag даёт внешнему деплою попросить процесс выйти САМ
(дойти до ENGINE.shutdown()/RUNNER.shutdown()), не убивая его точечно.

Проверяем: без флага watcher не срабатывает и не жрёт CPU в холостую (лишь
раз в секунду), появление флага вызывает on_stop РОВНО один раз и сам себя
удаляет (не срабатывает повторно при следующем запуске), поддерживает и
синхронный, и асинхронный колбэк (два реальных места вызова в run.py:
asyncio.Event.set — синхронный, Dispatcher.stop_polling() — корутина).

Запуск: .venv/Scripts/python.exe tests/test_graceful_stop.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_gracefulstop.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_gracefulstop")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")

import importlib.util
spec = importlib.util.spec_from_file_location("run_module", ROOT / "run.py")
run_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run_module)

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


async def main():
    # ИЗОЛИРОВАННЫЙ путь флага, НЕ data/stop.flag: этот же файл слушает боевой
    # процесс, если он уже задеплоен с этим кодом (а он именно так и есть после
    # деплоя 04.08). Тест на общем пути один раз уже поймал реальную гонку —
    # боевой вотчер подхватывал и удалял флаг раньше тестового (flaky timeout),
    # а в худшем случае это значило бы, что прогон тестов ШТАТНО ОСТАНАВЛИВАЕТ
    # боевого бота как побочный эффект. Свой путь на функцию исключает и то, и
    # другое: _watch_stop_flag(on_stop, flag_path=...) параметризован для этого.
    flag = str(ROOT / "data" / "_state_test_gracefulstop" / "stop.flag")
    os.makedirs(os.path.dirname(flag), exist_ok=True)
    try:
        os.remove(flag)
    except FileNotFoundError:
        pass

    # ============ 1) без флага — watcher висит, on_stop НЕ вызван =================
    calls = []
    task = asyncio.create_task(
        run_module._watch_stop_flag(lambda: calls.append("sync"), flag_path=flag))
    await asyncio.sleep(1.3)   # чуть больше одного цикла опроса (1с)
    check("без флага on_stop не вызывался", calls == [])
    check("watcher всё ещё жив (не завершился сам)", not task.done())
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    # ============ 2) появился флаг — синхронный on_stop вызван РОВНО один раз =====
    calls = []
    task = asyncio.create_task(
        run_module._watch_stop_flag(lambda: calls.append("sync"), flag_path=flag))
    await asyncio.sleep(0.2)
    with open(flag, "w") as f:
        f.write("stop")
    await asyncio.wait_for(task, timeout=3)
    check("синхронный on_stop вызван ровно один раз", calls == ["sync"])
    check("флаг сам удалился после срабатывания", not os.path.exists(flag))
    check("watcher корутина завершилась (не висит вечно)", task.done())

    # ============ 3) асинхронный on_stop (как dp.stop_polling()) тоже дожидается ===
    async_calls = []
    async def _async_stop():
        await asyncio.sleep(0.05)
        async_calls.append("async")
    task = asyncio.create_task(run_module._watch_stop_flag(_async_stop, flag_path=flag))
    await asyncio.sleep(0.2)
    with open(flag, "w") as f:
        f.write("stop")
    await asyncio.wait_for(task, timeout=3)
    check("асинхронный on_stop реально дождался (await), не просто вызван",
          async_calls == ["async"])
    check("флаг снова сам удалился", not os.path.exists(flag))

    # ============ 4) исключение в on_stop не роняет watcher молча в никуда ========
    # (сам watcher должен хотя бы завершиться, а не зависнуть навечно съедая флаг)
    def _boom():
        raise RuntimeError("boom")
    task = asyncio.create_task(run_module._watch_stop_flag(_boom, flag_path=flag))
    await asyncio.sleep(0.2)
    with open(flag, "w") as f:
        f.write("stop")
    try:
        await asyncio.wait_for(task, timeout=3)
        raised = task.exception()
    except asyncio.TimeoutError:
        raised = "TIMEOUT"
        task.cancel()
    check("watcher не зависает вечно, если on_stop падает",
          raised != "TIMEOUT")
    try:
        os.remove(flag)
    except FileNotFoundError:
        pass

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
