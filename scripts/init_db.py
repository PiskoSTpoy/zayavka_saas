# -*- coding: utf-8 -*-
"""Создать таблицы БД (идемпотентно).  python scripts/init_db.py"""
import asyncio, sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db import init_db, dispose


async def main():
    await init_db()
    print("БД инициализирована.")
    await dispose()


if __name__ == "__main__":
    asyncio.run(main())
