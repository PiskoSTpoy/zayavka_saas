# -*- coding: utf-8 -*-
"""
Приём оплаты через ЮKassa (разовые платежи).

ПОЧЕМУ ОПРОС, А НЕ ВЕБХУК. ЮKassa умеет слать уведомления на HTTPS-эндпоинт, но
сервис работает на компьютере владельца — белого IP и домена нет, вебхук просто не
дойдёт. Поэтому после создания платежа фоновая задача сама спрашивает статус, пока
он не станет окончательным. Когда появится VPS с доменом — вебхук можно добавить,
а этот путь останется запасным.

Режим один: РАЗОВЫЙ платёж (владелец — самозанятый, автосписание доступно с ИП).
SDK синхронный, поэтому все вызовы уходят в отдельный поток (asyncio.to_thread).
"""
from __future__ import annotations

import asyncio
import logging
import uuid

from app import config

log = logging.getLogger("payments")

# Финальные статусы ЮKassa: дальше они не меняются.
FINAL_OK = "succeeded"
FINAL_FAIL = {"canceled"}


def is_configured() -> bool:
    """Готовы ли ключи. Без них кнопка оплаты не показывается."""
    return bool(config.YOOKASSA_SHOP_ID and config.YOOKASSA_SECRET_KEY)


def _configure():
    from yookassa import Configuration
    Configuration.account_id = config.YOOKASSA_SHOP_ID
    Configuration.secret_key = config.YOOKASSA_SECRET_KEY


def _create_sync(amount_rub: int, description: str, return_url: str, metadata: dict) -> dict:
    from yookassa import Payment as YkPayment
    _configure()
    payload = {
        "amount": {"value": f"{amount_rub}.00", "currency": "RUB"},
        # capture=True — деньги списываются сразу, без отдельного подтверждения
        "capture": True,
        "confirmation": {"type": "redirect", "return_url": return_url},
        "description": description[:128],
        "metadata": metadata,
    }
    # Ключ идемпотентности обязателен: без него повторный запрос при обрыве сети
    # создаст ВТОРОЙ платёж и с клиента спишут дважды.
    p = YkPayment.create(payload, str(uuid.uuid4()))
    return {
        "id": p.id,
        "status": p.status,
        "url": (p.confirmation.confirmation_url if p.confirmation else ""),
    }


def _status_sync(payment_id: str) -> str:
    from yookassa import Payment as YkPayment
    _configure()
    return YkPayment.find_one(payment_id).status


async def create_payment(amount_rub: int, description: str, return_url: str,
                         metadata: dict | None = None) -> dict:
    """Создать платёж. Возвращает {id, status, url} либо {error}."""
    if not is_configured():
        return {"error": "ЮKassa не настроена (нет YOOKASSA_SHOP_ID / YOOKASSA_SECRET_KEY)"}
    try:
        res = await asyncio.to_thread(
            _create_sync, amount_rub, description, return_url, metadata or {})
        log.info("создан платёж %s на %s ₽", res.get("id"), amount_rub)
        return res
    except Exception as e:
        log.error("не удалось создать платёж: %s", e)
        return {"error": str(e)}


async def get_status(payment_id: str) -> str:
    """Статус платежа: pending | waiting_for_capture | succeeded | canceled | unknown."""
    if not is_configured():
        return "unknown"
    try:
        return await asyncio.to_thread(_status_sync, payment_id)
    except Exception as e:
        log.warning("статус платежа %s недоступен: %s", payment_id, e)
        return "unknown"


async def wait_for_payment(payment_id: str, timeout: float = 1800, interval: float = 5) -> str:
    """Дождаться окончательного статуса (по умолчанию до 30 минут).

    Опрос редкий: платёж живёт долго, частые запросы без нужды нагружают API.
    """
    waited = 0.0
    while waited < timeout:
        await asyncio.sleep(interval)
        waited += interval
        st = await get_status(payment_id)
        if st == FINAL_OK or st in FINAL_FAIL:
            return st
    return "expired"
