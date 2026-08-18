# -*- coding: utf-8 -*-
"""ПОТОК SMS-КОДОВ НА ЖИВЫЕ НОМЕРА (боевой инцидент 18.08).

Клиент прислал скриншот с десятками сообщений «Вводить только в MAX. Код: ...»
и спросил: «Это бот хуярит?». Да, это был наш бот. В логе — 286 запросов кода.

Цепочка отказа:
  1. MAX инвалидировал токены (следствие истории с «Приложение устарело»).
  2. pymax вычистил записи о сессии, но САМ ФАЙЛ session.db остался на диске
     (12 КБ, таблица `sessions` — 0 строк).
  3. Самопроверка движка раз в 5 минут проверяла `os.path.exists(session.db)`
     — проверка проходила — и поднимала аккаунт.
  4. pymax сессии не находил, объявлял «authentication required» и САМ дёргал
     провайдер за кодом, то есть ЗАКАЗЫВАЛ У MAX НОВУЮ SMS.
  5. Три номера × каждые 5 минут × сутки = поток кодов живым людям.

Два независимых рубежа, оба проверяются здесь:
  • has_saved_session() смотрит СОДЕРЖИМОЕ session.db, а не наличие файла —
    мёртвую сессию движок больше не поднимает;
  • _Provider по умолчанию ЗАКРЫТ: на автоподъёме запрос кода немедленно
    падает с NoInteractiveLogin и до MAX не доходит. Даже если рубеж выше
    когда-нибудь обойдут, SMS клиенту не уйдёт.

Запуск: .venv/Scripts/python.exe tests/test_max_no_sms_storm.py"""
import asyncio, os, sys, pathlib, sqlite3
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///" + str(ROOT / "data" / "test_maxsms.db")
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_maxsms")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_maxsms.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, dispose
from app.engine import max_adapter as ma

ok = fail = 0
TMP = ROOT / "data" / "_maxsms_tmp"


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print("  [OK] " + name)
    else:
        fail += 1
        print("  [FAIL] " + name)


def make_session_dir(name, rows):
    """Создаёт work_dir с session.db: rows=0 — ровно тот битый случай из боя."""
    d = TMP / name
    _sh.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(d / "session.db")
    con.execute("CREATE TABLE sessions (token TEXT, device_id TEXT)")
    for i in range(rows):
        con.execute("INSERT INTO sessions VALUES (?,?)", ("tok%d" % i, "dev%d" % i))
    con.commit()
    con.close()
    return str(d)


async def main():
    await init_db()
    _sh.rmtree(TMP, ignore_errors=True)

    print("-- 1. Рубеж №1: пустой session.db больше не считается рабочей сессией --")
    empty = make_session_dir("empty", rows=0)      # боевой случай: файл есть, записей нет
    good = make_session_dir("good", rows=1)
    missing = str(TMP / "nope")
    check("пустая сессия (файл есть, 0 записей) -> сессии НЕТ",
          ma.has_saved_session(empty) is False)
    check("нормальная сессия -> сессия ЕСТЬ", ma.has_saved_session(good) is True)
    check("файла нет вовсе -> сессии нет", ma.has_saved_session(missing) is False)

    # Битый файл не должен ронять запуск движка
    broken = TMP / "broken"
    broken.mkdir(parents=True, exist_ok=True)
    (broken / "session.db").write_bytes(b"not a database at all")
    raised = ""
    try:
        r = ma.has_saved_session(str(broken))
    except Exception as e:
        raised = str(e)
        r = None
    check("битый файл не роняет проверку, а честно отвечает «нет»",
          raised == "" and r is False)

    print("\n-- 2. Рубеж №2: автоподъём НЕ МОЖЕТ запросить SMS --")
    p = ma._Provider()                       # как создаётся для автоподъёма
    check("по умолчанию провайдер ЗАКРЫТ", p.allow_interactive is False)
    raised2 = ""
    try:
        await asyncio.wait_for(p.get_code("+79990000000"), timeout=3)
    except ma.NoInteractiveLogin as e:
        raised2 = "NoInteractiveLogin"
    except asyncio.TimeoutError:
        raised2 = "ЗАВИС — значит запрос к MAX ушёл бы"
    except Exception as e:
        raised2 = type(e).__name__
    check("запрос кода на автоподъёме падает сразу (SMS к MAX не уходит)",
          raised2 == "NoInteractiveLogin")
    check("событие «нужен код» НЕ выставлено — никто не ждёт ввода",
          not p.needed.is_set())

    raised3 = ""
    try:
        await asyncio.wait_for(p.get_password("+79990000000"), timeout=3)
    except ma.NoInteractiveLogin:
        raised3 = "NoInteractiveLogin"
    except asyncio.TimeoutError:
        raised3 = "ЗАВИС"
    check("запрос облачного пароля на автоподъёме тоже закрыт",
          raised3 == "NoInteractiveLogin")

    print("\n-- 3. Явный вход человеком по-прежнему работает --")
    p2 = ma._Provider()
    p2.allow_interactive = True              # ровно это делает begin()
    task = asyncio.create_task(p2.get_code("+79990000000"))
    for _ in range(50):
        await asyncio.sleep(0.01)
        if p2.needed.is_set():
            break
    check("при явном входе провайдер ЖДЁТ код (событие выставлено)",
          p2.needed.is_set())
    check("код принимается", p2.provide("123456") is True)
    got = await asyncio.wait_for(task, timeout=3)
    check("введённый код доходит до pymax", got == "123456")

    print("\n-- 4. begin() открывает провайдеры, start_existing() — нет --")
    import inspect
    src_begin = inspect.getsource(ma.MaxAccount.begin)
    src_auto = inspect.getsource(ma.MaxAccount.start_existing)
    check("begin() (явный вход) разрешает интерактив",
          "allow_interactive = True" in src_begin)
    check("start_existing() (автоподъём) интерактив НЕ включает",
          "allow_interactive = True" not in src_auto)

    print("\n-- 5. Движок проверяет содержимое сессии, а не файл --")
    src_mgr = inspect.getsource(
        __import__("app.engine.manager", fromlist=["x"]).EngineManager._start_tenant_max)
    check("используется has_saved_session (а не os.path.exists)",
          "has_saved_session" in src_mgr)
    check("старая проверка «файл существует» убрана",
          'os.path.exists(os.path.join(wd, "session.db"))' not in src_mgr)

    _sh.rmtree(TMP, ignore_errors=True)
    await dispose()
    print("\nИТОГ: OK=%d FAIL=%d" % (ok, fail))
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
