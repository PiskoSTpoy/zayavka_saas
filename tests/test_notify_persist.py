# -*- coding: utf-8 -*-
"""Просьба 05.08: «уведомление, что аккаунт ломается» реально бесило владельца —
не потому что оно бесполезное, а потому что дублировалось на КАЖДОМ рестарте
движка. За 04.08 было 30+ рестартов (активная разработка), и один и тот же
УЖЕ известный сломанный аккаунт (WA/MAX, который просто ждал ручной
переподвязки) слал «отключился» заново при каждом рестарте — владелец получал
одно и то же предупреждение по 3-4 раза за час.

Причина: _wa_notified/_max_notified были ОБЫЧНЫМИ in-memory set() — жили только
в памяти ОДНОГО процесса, и любой рестарт (даже штатный, через stop.flag)
обнулял «уже предупредили». Чинится файлом data/notify_state.json — ключ
"wa:<id>"/"max:<id>" → unix-время последнего уведомления, кулдаун 24ч,
переживает любой рестарт процесса.

Этот тест проверяет ИМЕННО персистентность — что состояние реально доживает до
НОВОГО EngineManager(), как было бы после рестарта. Поведенческие сценарии
(1-й провал не уведомляет, 2-й уведомляет, реконнект снимает отметку и т.п.)
уже покрыты test_wa_health.py/test_max_health.py — здесь не дублируем их.

Запуск: .venv/Scripts/python.exe tests/test_notify_persist.py"""
import asyncio, os, sys, pathlib, time
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_notifypersist.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_notifypersist")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_notifypersist.db"
if _dbf.exists():
    _dbf.unlink()

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


async def main():
    from app.engine.manager import EngineManager, _NOTIFY_STATE_FILE, _NOTIFY_COOLDOWN_SEC

    check("_NOTIFY_STATE_FILE указывает в изолированный тестовый каталог (не боевой)",
          "_state_test_notifypersist" in _NOTIFY_STATE_FILE)

    # ============ 1) свежий движок — чистое состояние (файла ещё нет) ==============
    try:
        os.remove(_NOTIFY_STATE_FILE)
    except FileNotFoundError:
        pass
    eng1 = EngineManager()
    check("на чистой БД notify_state пуст", eng1._notify_state == {})
    check("первый вызов _should_notify('wa:1') — можно слать", eng1._should_notify("wa:1"))

    # ============ 2) ЭТО И ЕСТЬ ГЛАВНАЯ ПРОВЕРКА: «рестарт» = новый EngineManager()
    #    видит отметку, сделанную ПРЕДЫДУЩИМ экземпляром — раньше (in-memory set)
    #    это было бы невозможно, отсюда и дублирование пушей на каждом рестарте.
    eng2 = EngineManager()
    check("НОВЫЙ EngineManager() (имитация рестарта) ЗНАЕТ о предыдущем уведомлении",
          "wa:1" in eng2._notify_state)
    check("повторный _should_notify('wa:1') сразу после 'рестарта' — НЕ слать "
          "(кулдаун пережил рестарт — это и есть баг 04.08, теперь починен)",
          eng2._should_notify("wa:1") is False)

    # ============ 3) разные каналы (wa/max) друг другу не мешают ===================
    check("_should_notify('max:1') — отдельный ключ, можно слать несмотря на wa:1",
          eng2._should_notify("max:1"))
    check("_should_notify('wa:2') — другой account_id того же канала, тоже можно",
          eng2._should_notify("wa:2"))

    # ============ 4) кулдаун реально соблюдается по времени, не просто «навсегда» ===
    eng3 = EngineManager()
    old_ts = time.time() - _NOTIFY_COOLDOWN_SEC - 10   # чуть больше суток назад
    eng3._notify_state["wa:99"] = old_ts
    eng3._save_notify_state()
    eng4 = EngineManager()
    check("отметка старше кулдауна (>24ч) — новое уведомление снова разрешено",
          eng4._should_notify("wa:99") is True)

    fresh_ts_check = EngineManager()
    check("а вот только что обновлённая — уже нет (кулдаун считается от времени, а "
          "не 'разрешить один раз при первом __init__ после рестарта')",
          fresh_ts_check._should_notify("wa:99") is False)

    # ============ 5) _clear_notify реально удаляет ключ, не просто «занулил бы» ====
    eng5 = EngineManager()
    check("wa:1 всё ещё в состоянии перед очисткой", "wa:1" in eng5._notify_state)
    eng5._clear_notify("wa:1")
    check("после _clear_notify ключ пропал из памяти", "wa:1" not in eng5._notify_state)
    eng6 = EngineManager()
    check("и после 'рестарта' очистка тоже видна — реально записалась на диск",
          "wa:1" not in eng6._notify_state)
    check("после очистки новое уведомление снова разрешено сразу (без ожидания кулдауна)",
          eng6._should_notify("wa:1") is True)

    # ============ 6) файл на диске — обычный читаемый JSON, не бинарный формат =====
    import json
    with open(_NOTIFY_STATE_FILE, encoding="utf-8") as f:
        raw = json.load(f)
    check("файл состояния — валидный JSON с ключами-строками",
          isinstance(raw, dict) and all(isinstance(k, str) for k in raw))

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
