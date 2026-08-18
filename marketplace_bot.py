# -*- coding: utf-8 -*-
"""
Точка входа бота-маркетплейса подписок (просьба 04.08, прототип по образцу
конкурента Yellty). Намеренно ОТДЕЛЬНЫЙ процесс от run.py — просьба была
«сделай отдельно, потом добавим в нашего». Свой lock-файл, свой токен
(MARKETPLACE_BOT_TOKEN в .env), общая база с основным движком (переиспользует
categories тенанта MARKETPLACE_TENANT_ID).

Запуск:  .venv/Scripts/python.exe marketplace_bot.py
"""
from __future__ import annotations

import asyncio
import logging
import os

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties

from app import config
from app.db import init_db, dispose

_LOCK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "marketplace.lock")


def _acquire_lock() -> bool:
    try:
        os.makedirs(os.path.dirname(_LOCK), exist_ok=True)
        if os.path.exists(_LOCK):
            try:
                old = int((open(_LOCK, encoding="utf-8").read() or "0").strip())
            except Exception:
                old = 0
            if old and old != os.getpid():
                try:
                    if os.name == "nt":
                        import ctypes
                        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, old)
                        if h:
                            ctypes.windll.kernel32.CloseHandle(h)
                            return False   # другой процесс уже держит лок
                except Exception:
                    pass
        with open(_LOCK, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass
    return True


async def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log = logging.getLogger("marketplace_main")

    if not _acquire_lock():
        log.error("marketplace_bot уже запущен (data/marketplace.lock). Второй не стартую.")
        return
    if not config.MARKETPLACE_BOT_TOKEN:
        log.error("MARKETPLACE_BOT_TOKEN пуст в .env — нечем стартовать.")
        return

    await init_db()   # заодно создаст marketplace_subscribers/marketplace_subscriptions

    from app.marketplace.bot import router
    bot = Bot(config.MARKETPLACE_BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    dp.include_router(router)

    me = await bot.get_me()
    log.info("Маркетплейс-бот @%s запущен (tenant_id=%s)",
             me.username, config.MARKETPLACE_TENANT_ID)
    try:
        await dp.start_polling(bot, handle_signals=False)
    finally:
        await bot.session.close()
        await dispose()
        try:
            if os.path.exists(_LOCK) and int(open(_LOCK).read().strip() or 0) == os.getpid():
                os.remove(_LOCK)
        except Exception:
            pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
