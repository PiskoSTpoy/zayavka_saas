# -*- coding: utf-8 -*-
"""
Логин owner-userbot'а (твой Telegram-аккаунт) для АВТО-создания клиентских ботов
через @BotFather.

Файловый ввод (чтобы можно было запускать в фоне и подавать код/пароль ассистентом):
  • код из Telegram   → пиши в data/owner_code.txt
  • облачный пароль    → пиши в data/owner_pass.txt (если на аккаунте включён 2FA)

Скрипт сам отправит код на номер OWNER_TG_PHONE, дождётся появления файла с кодом,
залогинится и сохранит сессию в data/owner_userbot.session. После этого
автосоздание ботов работает без ручной вставки токена.

Запуск (обычно в фоне):  .venv/Scripts/python.exe scripts/login_owner.py
"""
import asyncio, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config

CODE_FILE = os.path.join(str(config.DATA_DIR), "owner_code.txt")
PASS_FILE = os.path.join(str(config.DATA_DIR), "owner_pass.txt")
STATUS_FILE = os.path.join(str(config.DATA_DIR), "owner_login_status.txt")


def _status(msg: str):
    print(msg, flush=True)
    try:
        with open(STATUS_FILE, "w", encoding="utf-8") as f:
            f.write(msg)
    except Exception:
        pass


def _wait_file(path: str, label: str, timeout: float = 600) -> str:
    _status(f"WAIT_{label}")
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                val = f.read().strip()
            try:
                os.remove(path)
            except OSError:
                pass
            if val:
                return val
        time.sleep(2)
    raise TimeoutError(f"не дождался {label}")


async def main():
    if not (config.OWNER_TG_API_ID and config.OWNER_TG_API_HASH and config.OWNER_TG_PHONE):
        _status("ERROR: заполни OWNER_TG_API_ID/HASH/PHONE в .env")
        return
    # чистим прошлые файлы кода/пароля
    for p in (CODE_FILE, PASS_FILE):
        try:
            os.remove(p)
        except OSError:
            pass

    from telethon import TelegramClient
    from telethon.errors import SessionPasswordNeededError

    client = TelegramClient(config.OWNER_TG_SESSION, int(config.OWNER_TG_API_ID), config.OWNER_TG_API_HASH)
    await client.connect()
    if await client.is_user_authorized():
        me = await client.get_me()
        _status(f"ALREADY_OK @{me.username or me.id}")
        await client.disconnect()
        return

    _status("SENDING_CODE")
    sent = await client.send_code_request(config.OWNER_TG_PHONE)
    code = await asyncio.to_thread(_wait_file, CODE_FILE, "CODE")
    try:
        await client.sign_in(config.OWNER_TG_PHONE, code=code, phone_code_hash=sent.phone_code_hash)
    except SessionPasswordNeededError:
        pw = await asyncio.to_thread(_wait_file, PASS_FILE, "PASSWORD")
        await client.sign_in(password=pw)

    me = await client.get_me()
    _status(f"DONE_OK @{me.username or me.id} id={me.id}")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
