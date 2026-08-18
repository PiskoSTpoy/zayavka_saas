# -*- coding: utf-8 -*-
"""
Централизованные настройки SaaS-форвардера.

Всё, что зависит от машины/окружения (токены, ключи, пути) — берём из .env,
НИКОГДА не хардкодим секреты в коде. Значения по умолчанию рассчитаны на
локальный запуск на ПК (Фаза 1), потом та же кодовая база переезжает на VPS
сменой .env.
"""
from __future__ import annotations

import os
from pathlib import Path

try:
    from dotenv import load_dotenv
except Exception:  # dotenv не обязателен, но удобен
    def load_dotenv(*_a, **_k):
        return False

# Корень проекта = папка на уровень выше app/
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)

# Загружаем .env из корня проекта (если есть)
load_dotenv(BASE_DIR / ".env")


def _get(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _get_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# --- Главный (регистрационный) бот: твой бот, куда приходят клиенты ---
REGISTRAR_BOT_TOKEN = _get("REGISTRAR_BOT_TOKEN")

# --- ЕДИНЫЙ БОТ (просьба 13.08): одна точка входа вместо «свой бот на контору».
# Внутри — витрина, админ-панель, подписки и тот же кабинет; какую контору
# обслуживаем, определяется ПО ПОЛЬЗОВАТЕЛЮ, а не по токену бота.
#
# Пусто — единый бот не поднимается, и всё работает по-старому (кабинет-боты на
# каждую контору). Это ГЛАВНАЯ страховка переезда: старые кабинеты крутятся
# параллельно, и откат сводится к очистке одной строки в .env.
UNI_BOT_TOKEN = _get("UNI_BOT_TOKEN")

# --- Бот-сторож (просьба 04.08): уведомления «бот упал/завис» идут в ОТДЕЛЬНОГО
# бота, не в клиентский кабинет — чтобы алерт был виден, даже если сам кабинет
# завален другими сообщениями или временно недоступен. ---
WATCHDOG_BOT_TOKEN = _get("WATCHDOG_BOT_TOKEN")
WATCHDOG_CHAT_ID = _get_int("WATCHDOG_CHAT_ID", 0)

# --- Бот-маркетплейс подписок (просьба 04.08, прототип по образцу Yellty) ---
# Отдельный процесс (marketplace_bot.py), не связан с клиентскими кабинетами —
# владельцы техники подписываются на категории и получают заявки лично, без
# групповых чатов. MARKETPLACE_TENANT_ID — чьи категории (Category) показывать.
MARKETPLACE_BOT_TOKEN = _get("MARKETPLACE_BOT_TOKEN")
MARKETPLACE_TENANT_ID = _get_int("MARKETPLACE_TENANT_ID", 1)

# Telegram-аккаунт-владелец (userbot) для авто-создания клиентских ботов через
# @BotFather. Нужны api_id/api_hash с my.telegram.org и телефон владельца.
OWNER_TG_API_ID = _get("OWNER_TG_API_ID")
OWNER_TG_API_HASH = _get("OWNER_TG_API_HASH")
OWNER_TG_PHONE = _get("OWNER_TG_PHONE")
OWNER_TG_SESSION = str(DATA_DIR / "owner_userbot.session")

# ID твоих Telegram-аккаунтов-администраторов (через запятую) — им можно
# управлять SaaS'ом из главного бота (ручная активация, статистика).
ADMIN_TG_IDS = {
    int(x) for x in _get("ADMIN_TG_IDS", "").replace(" ", "").split(",") if x.strip().isdigit()
}

# --- База данных ---
# По умолчанию SQLite-файл рядом с проектом. Для переезда на Postgres достаточно
# задать DATABASE_URL=postgresql+asyncpg://user:pass@host/db в .env — код не меняется.
DATABASE_URL = _get("DATABASE_URL", f"sqlite+aiosqlite:///{DATA_DIR / 'saas.db'}")

# --- Шифрование секретов клиентов (сессии, облачные 2FA-пароли) ---
# Ключ Fernet (base64, 44 симв.). Генерируется скриптом scripts/gen_key.py.
# БЕЗ него сервис не поднимется — чужие пароли нельзя хранить в открытом виде.
SECRET_KEY = _get("SAAS_SECRET_KEY")

# --- Оплата (ЮKassa) ---
YOOKASSA_SHOP_ID = _get("YOOKASSA_SHOP_ID")
YOOKASSA_SECRET_KEY = _get("YOOKASSA_SECRET_KEY")
# Самозанятый: на старте разовые платежи, автосписание — позже при ИП.
YOOKASSA_MODE = _get("YOOKASSA_MODE", "manual")  # manual | single | recurrent

# --- Тарифы (базовые значения; редактируются в БД позже) ---
DEFAULT_PLAN_PRICE_RUB = _get_int("DEFAULT_PLAN_PRICE_RUB", 4990)
DEFAULT_PLAN_DAYS = _get_int("DEFAULT_PLAN_DAYS", 30)
# Сколько человек помещается в одну контору ПО ТАРИФУ (владелец + сотрудники).
# Подписка продаётся на организацию целиком, поэтому лимит здесь, а не на аккаунтах.
TEAM_LIMIT = _get_int("TEAM_LIMIT", 5)

# --- Прокси-пул (Фаза 3): пока один общий, потом по одному на аккаунт ---
DEFAULT_PROXY = _get("DEFAULT_PROXY", "")  # напр. socks5://127.0.0.1:10808

# --- WhatsApp (Node/Baileys воркер) ---
WA_WORKER_PORT = _get_int("WA_WORKER_PORT", 8799)
WA_DATA_DIR = str(DATA_DIR / "wa_auth")
NODE_BIN = _get("NODE_BIN", "node")  # путь к node, если не в PATH
# WhatsApp ВКЛЮЧЁН по умолчанию — это основной канал бизнеса. Флаг оставлен как
# аварийный рубильник (WHATSAPP_ENABLED=0 в .env) на случай, если линк-устройство
# начнёт флапать пушами; в норме WhatsApp работает в подключении, источнике и рассылке.
WHATSAPP_ENABLED = _get("WHATSAPP_ENABLED", "1").strip().lower() in {"1", "true", "yes"}

# --- Разное ---
LOG_LEVEL = _get("LOG_LEVEL", "INFO")

# ⚠️ ТЕСТОВЫЙ РЕЖИМ: OPEN_ACCESS=1 отключает проверку владельца в клиентских
# кабинетах И админ-проверку главного бота — ЛЮБОЙ человек получает полный доступ
# ко всем ботам (может менять источники, удалять группы, активировать подписки).
# Только для закрытого тестирования; в бою обязан быть 0/пусто.
OPEN_ACCESS = _get("OPEN_ACCESS", "").strip().lower() in {"1", "true", "yes"}


def missing_required(for_full_run: bool = True) -> list[str]:
    """Список незаполненных обязательных настроек — чтобы падать с понятным
    сообщением, а не с загадочной ошибкой внутри библиотеки."""
    miss = []
    if not SECRET_KEY:
        miss.append("SAAS_SECRET_KEY (сгенерируй: python scripts/gen_key.py)")
    # ГЛАВНЫЙ БОТ НЕОБЯЗАТЕЛЕН. Базовый сценарий продукта — ОДИН бот на контору:
    # человек заходит в него, привязывает свои мессенджеры и шлёт заявки. Витрина
    # с регистрацией и оплатой (главный бот) нужна, только когда продаём сервис
    # другим конторам. Без токена просто не поднимаем витрину — кабинеты работают.
    return miss
