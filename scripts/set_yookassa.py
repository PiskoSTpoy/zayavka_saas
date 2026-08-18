# -*- coding: utf-8 -*-
"""
Ввод ключей ЮKassa и НЕМЕДЛЕННАЯ проверка, что они рабочие.

Зачем отдельный скрипт: секретный ключ — это доступ к деньгам. Его нельзя
пересылать в переписке и нельзя хранить где-либо, кроме .env этого сервиса.
Скрипт спрашивает ключ прямо в вашем терминале (ввод не отображается),
кладёт его в .env и тут же дёргает ЮKassa, чтобы вы не узнали об опечатке
через неделю от клиента, который не смог заплатить.

Запуск:
    .venv\\Scripts\\python.exe scripts\\set_yookassa.py

Где взять: yookassa.ru → войти → «Интеграция» → «Ключи API».
  • shopId — короткое число (например 123456)
  • секретный ключ — длинная строка: test_... (тестовый магазин) или live_...
"""
from __future__ import annotations

import getpass
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
ENV = ROOT / ".env"
sys.path.insert(0, str(ROOT))


def _ask(prompt: str, secret: bool = False) -> str:
    """Спросить значение. Секрет скрываем — но только если это настоящий терминал.

    На Windows getpass читает символы прямо с консоли и НЕ видит ввод, переданный
    скриптом или через пайп: без этой проверки запуск из автоматизации висел бы
    вечно, ничего не показывая.
    """
    try:
        if secret:
            if sys.stdin is not None and sys.stdin.isatty():
                return getpass.getpass(prompt).strip()
            print("(скрытый ввод недоступен в этом окне — ключ будет виден на экране)")
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print("\nОтменено — ничего не записано.")
        sys.exit(1)


def _write_env(pairs: dict[str, str]) -> None:
    """Обновить .env, не потеряв остальные настройки и не наплодив дублей."""
    lines = ENV.read_text(encoding="utf-8").splitlines() if ENV.exists() else []
    for key, value in pairs.items():
        pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
        for i, line in enumerate(lines):
            if pattern.match(line):
                lines[i] = f"{key}={value}"
                break
        else:
            lines.append(f"{key}={value}")
    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    print("=" * 68)
    print("Подключение ЮKassa к форвардеру заявок")
    print("=" * 68)
    print("Ключи берутся здесь: yookassa.ru → Интеграция → Ключи API")
    print("Секретный ключ при вводе НЕ отображается — это нормально, печатайте вслепую.")
    print("Начать лучше с ТЕСТОВОГО магазина (ключ начинается с test_): пройдёте")
    print("весь путь оплаты без реальных денег.\n")

    shop_id = _ask("shopId (число): ")
    if not shop_id.isdigit():
        print("❌ shopId — это число из кабинета ЮKassa. Похоже, скопировалось что-то другое.")
        return 1

    secret = _ask("Секретный ключ (ввод скрыт): ", secret=True)
    if not secret:
        print("❌ Пустой ключ — нечего сохранять.")
        return 1
    if not (secret.startswith("test_") or secret.startswith("live_")):
        print("⚠️  Ключ обычно начинается с test_ или live_. Проверьте, что скопировали "
              "именно секретный ключ, а не shopId и не токен OAuth.")
        if _ask("Всё равно продолжить? (да/нет): ").lower() not in ("да", "y", "yes"):
            return 1

    # --- Проверка ДО записи: незачем сохранять заведомо нерабочий ключ ---
    print("\nПроверяю ключи в ЮKassa…")
    try:
        from yookassa import Configuration, Settings
        from yookassa.domain.exceptions import ForbiddenError, UnauthorizedError
        Configuration.account_id = shop_id
        Configuration.secret_key = secret
        me = Settings.get_account_settings()
    except UnauthorizedError:
        print("❌ ЮKassa отвергла эту пару shopId + ключ (401).")
        print("   Причина почти всегда одна: shopId и ключ из РАЗНЫХ магазинов "
              "(например shopId боевого, а ключ тестового), либо ключ скопирован не целиком.")
        print("\nНичего не записано — .env остался прежним.")
        return 1
    except ForbiddenError:
        print("❌ Ключ верный, но у него нет прав на этот запрос (403).")
        print("   В кабинете ЮKassa выдайте ключу права на приём платежей.")
        print("\nНичего не записано — .env остался прежним.")
        return 1
    except Exception as e:
        text = str(e)
        print(f"❌ Не удалось проверить ключи: {text}")
        if any(w in text for w in ("Connection", "Max retries", "timed out", "getaddrinfo")):
            print("   Похоже на проблему со связью, а не с ключами. Проверьте интернет и повторите.")
        print("\nНичего не записано — .env остался прежним.")
        return 1

    mode = "ТЕСТОВЫЙ (деньги не списываются)" if getattr(me, "test", False) else "БОЕВОЙ (реальные деньги)"
    print(f"✅ Ключи рабочие. Магазин: {getattr(me, 'account_id', shop_id)}, "
          f"статус: {getattr(me, 'status', '?')}, режим: {mode}")

    if getattr(me, "fiscalization_enabled", False):
        print("ℹ️  У магазина включена фискализация — ЮKassa ждёт данные чека (54-ФЗ) "
              "в каждом платеже. Сейчас сервис чеки НЕ передаёт: платёж создастся, "
              "но чек не уйдёт. Скажите мне — добавлю передачу чека.")

    _write_env({
        "YOOKASSA_SHOP_ID": shop_id,
        "YOOKASSA_SECRET_KEY": secret,
    })
    print(f"\n💾 Записано в {ENV}")
    print("\nОсталось перезапустить сервис, чтобы он прочитал новые ключи:")
    print("   Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
          "Where-Object { $_.CommandLine -match 'run\\.py' } | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
    print("   (сторож поднимет его сам за минуту — процесс убивать безопасно)")
    print("\nПосле этого кнопка «💳 Оплатить» в главном боте выдаст живой счёт.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
