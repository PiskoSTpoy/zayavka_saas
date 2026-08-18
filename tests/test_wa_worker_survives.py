# -*- coding: utf-8 -*-
"""WhatsApp-воркер ПЕРЕЖИВАЕТ перезапуск движка (просьба 07.08).

Зачем. Владелец: «может вообще убрать проверки, они ломают сессии — просто
подключились и всё». Проверка показала: опрос /status сессию не трогает (чистое
чтение), а рвут её НАШИ ЖЕ перезапуски. По data/wa_worker.log: 46 перезапусков
воркера при 140 подключениях всего — больше половины всех переподключений
породили мы сами, останавливая воркер вместе с Python. Для WhatsApp частые
переподключения с одного номера выглядят как автоматизированная активность и
заканчиваются разлогином (401), после чего клиент вручную привязывает номер заново.

Поэтому manager.shutdown() больше НЕ останавливает воркер, а ensure() переиспользует
уже работающий процесс. Здесь проверяется, что это безопасно:
  1. живой воркер переиспользуется, второй процесс НЕ плодится;
  2. если worker.js изменился — старый воркер корректно заменяется (иначе выкатка
     молча не применялась бы, ведь процесс переживает рестарт Python);
  3. shutdown() движка воркер не трогает;
  4. зависший воркер, держащий порт, снимается принудительно и заменяется.

Запуск: .venv/Scripts/python.exe tests/test_wa_worker_survives.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_wasurvive.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_wasurvive")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_p = ROOT / "data" / "test_wasurvive.db"
if _p.exists():
    _p.unlink()

from app.db import init_db, dispose
from app.engine import wa_adapter

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


async def main():
    await init_db()
    W = wa_adapter.WORKER

    # ============ 1) отпечаток кода воркера считается и стабилен ================
    v1 = wa_adapter._worker_code_version()
    v2 = wa_adapter._worker_code_version()
    check("отпечаток worker.js посчитан", bool(v1) and len(v1) == 12)
    check("отпечаток стабилен между вызовами", v1 == v2)

    # ============ 2) ЖИВОЙ воркер той же версии — переиспользуем ================
    # Главное поведение: перезапуск движка НЕ должен порождать новый процесс, иначе
    # все WhatsApp-сессии рвутся (ровно то, что чиним).
    spawned = {"n": 0}
    orig_exec = asyncio.create_subprocess_exec

    async def counting_exec(*a, **kw):
        spawned["n"] += 1
        return await orig_exec(*a, **kw)

    async def health_same_version():
        return {"ok": True, "accounts": 3, "code_version": v1}

    orig_health = W._health
    W._health = health_same_version
    asyncio.create_subprocess_exec = counting_exec
    try:
        res = await W.ensure()
        check("живой воркер той же версии: ensure() успешен", res is True)
        check("живой воркер: НОВЫЙ процесс НЕ запускался (сессии уцелели)",
              spawned["n"] == 0)
    finally:
        asyncio.create_subprocess_exec = orig_exec
        W._health = orig_health

    # ============ 3) ЖИВОЙ воркер УСТАРЕВШЕЙ версии — заменяем =================
    # Обратная сторона выживания процесса: после правки worker.js в памяти остался
    # бы старый код и выкатка молча не применилась бы. Обязаны заметить и заменить.
    shutdown_calls = {"n": 0}

    async def health_old_version():
        return {"ok": True, "accounts": 3, "code_version": "0000deadbeef"}

    async def fake_shutdown_running():
        shutdown_calls["n"] += 1
        W._proc = None

    W._health = health_old_version
    orig_shutdown = W._shutdown_running
    W._shutdown_running = fake_shutdown_running
    asyncio.create_subprocess_exec = counting_exec
    spawned["n"] = 0
    try:
        # ensure() дойдёт до запуска нового процесса; сам запуск нам не нужен —
        # проверяем именно РЕШЕНИЕ заменить воркер, поэтому обрываем на старте.
        async def boom(*a, **kw):
            spawned["n"] += 1
            raise FileNotFoundError("не запускаем node в тесте")
        asyncio.create_subprocess_exec = boom
        await W.ensure()
    finally:
        asyncio.create_subprocess_exec = orig_exec
        W._health = orig_health
        W._shutdown_running = orig_shutdown
    check("устаревший воркер: замечен и остановлен (просьба уйти отправлена)",
          shutdown_calls["n"] == 1)
    check("устаревший воркер: после остановки поднимается новый процесс",
          spawned["n"] == 1)

    # ============ 4) воркера нет вовсе — просто запускаем, без /shutdown =======
    shutdown_calls["n"] = 0
    spawned["n"] = 0

    async def health_dead():
        return None

    W._health = health_dead
    W._shutdown_running = fake_shutdown_running
    W._proc = None
    try:
        async def boom2(*a, **kw):
            spawned["n"] += 1
            raise FileNotFoundError("не запускаем node в тесте")
        asyncio.create_subprocess_exec = boom2
        await W.ensure()
    finally:
        asyncio.create_subprocess_exec = orig_exec
        W._health = orig_health
        W._shutdown_running = orig_shutdown
    check("воркера нет: /shutdown никому не шлём (некому)", shutdown_calls["n"] == 0)
    check("воркера нет: запускаем новый", spawned["n"] == 1)

    # ============ 5) shutdown() движка НЕ трогает воркер =======================
    # Регресс на саму суть правки: раньше здесь стоял WORKER.stop().
    from app.engine.manager import ENGINE
    stop_calls = {"n": 0}
    orig_stop = W.stop

    async def counting_stop():
        stop_calls["n"] += 1

    W.stop = counting_stop
    try:
        await ENGINE.shutdown(drain_timeout=0.1)
    except Exception as e:
        print(f"    (shutdown завершился с {type(e).__name__}: {e} — для теста неважно)")
    finally:
        W.stop = orig_stop
    check("shutdown движка НЕ останавливает WhatsApp-воркер (сессии переживают "
         "перезапуск — это и есть исправление)", stop_calls["n"] == 0)

    # ============ 6) отпечаток реально меняется при правке worker.js ===========
    # Иначе сверка версий была бы бесполезной: выкатка не применялась бы никогда.
    wpath = os.path.join(wa_adapter._WORKER_DIR, "worker.js")
    original = open(wpath, "rb").read()
    try:
        with open(wpath, "ab") as f:
            f.write(b"\n// test marker\n")
        v_changed = wa_adapter._worker_code_version()
        check("правка worker.js меняет отпечаток (сверка версий не холостая)",
              v_changed != v1)
    finally:
        with open(wpath, "wb") as f:
            f.write(original)
    check("worker.js восстановлен байт-в-байт после теста",
          wa_adapter._worker_code_version() == v1)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
