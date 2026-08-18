# -*- coding: utf-8 -*-
"""Тестовый режим OPEN_ACCESS: доступ ко всем ботам без проверок (и его выключение).
Запуск: .venv/Scripts/python.exe tests/test_open_access.py"""
import importlib, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


def _reload_config():
    from app import config
    return importlib.reload(config)


def main():
    # ── выключен ──
    # ВАЖНО: в боевом .env сейчас может стоять OPEN_ACCESS=1, а load_dotenv при
    # reload подхватит его, ЕСЛИ переменной нет в окружении. Пустая строка в
    # os.environ перекрывает .env (dotenv не переписывает существующие) и
    # означает «выключено».
    os.environ["OPEN_ACCESS"] = ""
    cfg = _reload_config()
    check("пустой OPEN_ACCESS = режим ВЫКЛЮЧЕН (даже при .env с 1)",
          cfg.OPEN_ACCESS is False)

    import app.registrar.bot as reg
    importlib.reload(reg)
    check("выключен: случайный пользователь НЕ админ", reg._is_admin(123456) is False)

    # ── мусорные значения не включают режим ──
    for junk in ("0", "false", "no", "", " "):
        os.environ["OPEN_ACCESS"] = junk
        cfg = _reload_config()
        if cfg.OPEN_ACCESS:
            check(f"значение {junk!r} не включает режим", False)
            break
    else:
        check("мусорные значения (0/false/no/пусто) не включают режим", True)

    # ── включён ──
    os.environ["OPEN_ACCESS"] = "1"
    cfg = _reload_config()
    check("OPEN_ACCESS=1 включает режим", cfg.OPEN_ACCESS is True)
    importlib.reload(reg)
    check("включён: любой пользователь — админ главного бота", reg._is_admin(123456) is True)

    # возвращаем как было, чтобы reload в других тестах не ловил хвост
    os.environ["OPEN_ACCESS"] = ""
    _reload_config()

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    main()
