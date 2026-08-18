# -*- coding: utf-8 -*-
"""
Авто-создание клиентского Telegram-бота через @BotFather.

Официального API для создания ботов НЕТ — единственный путь — userbot-владельца
(Telethon на ТВОЁМ номере) автоматизирует переписку с @BotFather:
    /newbot → <имя> → <username> → ловим строку с токеном.

Ограничения (важно помнить):
  • ~20 ботов на один аккаунт-владелец → при росте нужен ПУЛ owner-аккаунтов;
  • username должен быть глобально уникальным и оканчиваться на 'bot';
  • BotFather иногда меняет тексты/лимиты → парсинг ответа делаем терпимым.

Требует настроенной owner-сессии (scripts/login_owner.py). Если сессия не
настроена — вызываем ручной фолбэк (клиент/админ вставляет токен руками), чтобы
онбординг не вставал колом.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass

from app import config

BOTFATHER = "BotFather"

# Токен вида 123456789:AAExxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
TOKEN_RE = re.compile(r"\b(\d{6,}:[A-Za-z0-9_-]{30,})\b")


@dataclass
class ProvisionResult:
    ok: bool
    token: str = ""
    username: str = ""
    error: str = ""
    manual_required: bool = False


def _slugify_username(company: str, tenant_id: int) -> str:
    """Сгенерировать кандидат-username: латиница + '_bot'. Должен быть уникальным —
    добавляем tenant_id, при занятости пробуем суффиксы (в create_bot)."""
    base = re.sub(r"[^a-z0-9]", "", company.lower()) or "company"
    base = base[:20]
    return f"{base}_zayavki_{tenant_id}_bot"


def owner_configured() -> bool:
    return bool(config.OWNER_TG_API_ID and config.OWNER_TG_API_HASH and config.OWNER_TG_PHONE)


async def create_bot_via_botfather(company: str, tenant_id: int, display_name: str = "") -> ProvisionResult:
    """Создать бота через BotFather от имени owner-userbot.
    Если owner-сессия не настроена — вернуть manual_required=True (фолбэк)."""
    if not owner_configured():
        return ProvisionResult(ok=False, manual_required=True,
                               error="owner-userbot не настроен (OWNER_TG_* в .env)")

    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
    except Exception as e:  # pragma: no cover
        return ProvisionResult(ok=False, manual_required=True, error=f"telethon не установлен: {e}")

    display_name = display_name or f"{company} — заявки"
    username = _slugify_username(company, tenant_id)

    # Owner-сессия хранится строкой в data/ (создаётся scripts/login_owner.py).
    from app import config as _c
    session_path = _c.OWNER_TG_SESSION

    client = TelegramClient(session_path, int(config.OWNER_TG_API_ID), config.OWNER_TG_API_HASH)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            return ProvisionResult(ok=False, manual_required=True,
                                   error="owner-сессия не авторизована — запусти scripts/login_owner.py")

        async def _ask(text: str, timeout: float = 20.0) -> str:
            """Отправить BotFather сообщение и дождаться ответа."""
            async with client.conversation(BOTFATHER, timeout=timeout) as conv:
                await conv.send_message(text)
                resp = await conv.get_response()
                return resp.raw_text or ""

        # 1) /newbot
        r1 = await _ask("/newbot")
        # 2) отображаемое имя
        r2 = await _ask(display_name)
        # 3) username (с попытками при занятости)
        token = ""
        chosen = username
        for attempt in range(5):
            r3 = await _ask(chosen)
            m = TOKEN_RE.search(r3)
            if m:
                token = m.group(1)
                break
            if "taken" in r3.lower() or "занят" in r3.lower() or "try" in r3.lower():
                chosen = f"{username[:-4]}{attempt+1}_bot"
                continue
            # неизвестный ответ — прекращаем, уйдём в ручной фолбэк
            break

        if not token:
            return ProvisionResult(ok=False, manual_required=True,
                                   username=chosen, error="BotFather не вернул токен")

        return ProvisionResult(ok=True, token=token, username=chosen)
    except asyncio.TimeoutError:
        return ProvisionResult(ok=False, manual_required=True, error="BotFather не ответил (таймаут)")
    except Exception as e:
        return ProvisionResult(ok=False, manual_required=True, error=str(e))
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
