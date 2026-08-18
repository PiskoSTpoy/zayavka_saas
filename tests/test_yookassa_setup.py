# -*- coding: utf-8 -*-
"""Скрипт подключения ЮKassa: запись ключей в .env не должна ломать остальные
настройки (проверяем на копии, боевой .env не трогаем).
Запуск: .venv/Scripts/python.exe tests/test_yookassa_setup.py"""
import importlib.util, pathlib, sys, tempfile
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


def _load_script(env_path: pathlib.Path):
    """Загрузить скрипт как модуль и нацелить его на ВРЕМЕННЫЙ .env."""
    spec = importlib.util.spec_from_file_location(
        "set_yookassa", ROOT / "scripts" / "set_yookassa.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.ENV = env_path
    return mod


SAMPLE = """\
REGISTRAR_BOT_TOKEN=123:AAA
SAAS_SECRET_KEY=zzz=
YOOKASSA_SHOP_ID=
YOOKASSA_SECRET_KEY=
YOOKASSA_MODE=manual

# путь к node через слеши — обратный слеш ломал .env
NODE_BIN=C:/Program Files/nodejs/node.exe
OPEN_ACCESS=1
"""


def main():
    with tempfile.TemporaryDirectory() as tmp:
        env = pathlib.Path(tmp) / ".env"
        env.write_text(SAMPLE, encoding="utf-8")
        mod = _load_script(env)

        mod._write_env({"YOOKASSA_SHOP_ID": "987654",
                        "YOOKASSA_SECRET_KEY": "live_SecretKey_ABC"})
        text = env.read_text(encoding="utf-8")
        lines = [l for l in text.splitlines() if l.strip()]

        check("shopId записан", "YOOKASSA_SHOP_ID=987654" in text)
        check("секретный ключ записан", "YOOKASSA_SECRET_KEY=live_SecretKey_ABC" in text)
        check("ключи НЕ продублированы",
              sum(l.startswith("YOOKASSA_SHOP_ID=") for l in lines) == 1
              and sum(l.startswith("YOOKASSA_SECRET_KEY=") for l in lines) == 1)
        check("токен бота на месте", "REGISTRAR_BOT_TOKEN=123:AAA" in text)
        check("ключ шифрования со знаком = не покалечен", "SAAS_SECRET_KEY=zzz=" in text)
        check("путь к node уцелел", "NODE_BIN=C:/Program Files/nodejs/node.exe" in text)
        check("тестовый режим доступа уцелел", "OPEN_ACCESS=1" in text)
        check("комментарий не съеден", "# путь к node через слеши" in text)
        check("YOOKASSA_MODE не тронут", "YOOKASSA_MODE=manual" in text)

        # повторный прогон (человек ошибся и вводит заново) — перезапись, не дубли
        mod._write_env({"YOOKASSA_SHOP_ID": "111", "YOOKASSA_SECRET_KEY": "test_Second"})
        text2 = env.read_text(encoding="utf-8")
        lines2 = [l for l in text2.splitlines() if l.strip()]
        check("повторный ввод перезаписывает, а не добавляет",
              "YOOKASSA_SHOP_ID=111" in text2 and "987654" not in text2
              and sum(l.startswith("YOOKASSA_SHOP_ID=") for l in lines2) == 1)

        # .env без строк ЮKassa вообще — ключи должны ДОБАВИТЬСЯ
        env2 = pathlib.Path(tmp) / "bare.env"
        env2.write_text("REGISTRAR_BOT_TOKEN=1:B\n", encoding="utf-8")
        mod.ENV = env2
        mod._write_env({"YOOKASSA_SHOP_ID": "555", "YOOKASSA_SECRET_KEY": "test_X"})
        t3 = env2.read_text(encoding="utf-8")
        check("в .env без ЮKassa ключи добавляются",
              "YOOKASSA_SHOP_ID=555" in t3 and "REGISTRAR_BOT_TOKEN=1:B" in t3)

        # реальный config должен эти же имена и читать
        from app import config
        check("имена переменных совпадают с теми, что читает сервис",
              hasattr(config, "YOOKASSA_SHOP_ID") and hasattr(config, "YOOKASSA_SECRET_KEY"))

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    main()
