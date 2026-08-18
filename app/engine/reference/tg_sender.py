"""
Telegram-рассыльщик на Telethon (userbot).

Режимы:
  python tg_sender.py --list-groups   -> вывести id всех групп/каналов
  python tg_sender.py                  -> поднять HTTP-мост и рассылать по группам

Вход без интерактива: код подтверждения кладётся в файл tg_code.txt,
пароль 2FA (если есть) — в tg_password.txt. Подключение через прокси (xray).
"""
import asyncio
import datetime
import json
import os
import re
import sys
import time

import ai_reply
from aiohttp import web
from telethon import TelegramClient, events

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.environ.get("FORWARDER_CONFIG", "config.json")
CONFIG = json.load(open(os.path.join(BASE, CONFIG_FILE), encoding="utf-8"))

TG = CONFIG.get("telegram", {})
# api_id/api_hash можно переопределить env — для аккаунта из tdata нужен api Telegram
# Desktop (сессия привязана к нему): TG_API_ID=2040 TG_API_HASH=b18441a1ff607e10a989891a5462e627
API_ID = int(os.environ.get("TG_API_ID") or TG.get("api_id") or 0)
API_HASH = os.environ.get("TG_API_HASH") or TG.get("api_hash") or ""
# Параметры аккаунта можно переопределить через env — чтобы поднять ВТОРОЙ
# Telegram-аккаунт тем же кодом (своя сессия + порт + номер + файлы кода).
PHONE = (os.environ.get("TG_LOGIN_PHONE") or TG.get("phone") or "").strip()
TG_LABEL = os.environ.get("TG_LABEL", "TG")
SESSION_NAME = os.environ.get("TG_SESSION", "tg_session")
BRIDGE_HOST = TG.get("bridge_host", "127.0.0.1")
BRIDGE_PORT = int(os.environ.get("TG_BRIDGE_PORT") or TG.get("bridge_port", 8766))
DELAY_MIN = float(TG.get("delay_min_seconds", 2))
DELAY_MAX = float(TG.get("delay_max_seconds", 6))
PROXY_URL = (TG.get("proxy") or "").strip()

LIST_GROUPS = "--list-groups" in sys.argv

CODE_FILE = os.path.join(BASE, os.environ.get("TG_CODE_FILE", "tg_code.txt"))
PASSWORD_FILE = os.path.join(BASE, os.environ.get("TG_PASSWORD_FILE", "tg_password.txt"))


def parse_proxy(url: str):
    """'socks5://host:port' -> ('socks5', host, port) для Telethon (python-socks)."""
    if not url:
        return None
    m = re.match(r"(socks5|socks4|http)://(?:([^:@]+):([^@]+)@)?([^:]+):(\d+)", url)
    if not m:
        return None
    scheme, user, pwd, host, port = m.groups()
    if user:
        return (scheme, host, int(port), True, user, pwd)
    return (scheme, host, int(port))


PROXY = parse_proxy(PROXY_URL)

client = TelegramClient(
    os.path.join(BASE, SESSION_NAME),
    API_ID,
    API_HASH,
    proxy=PROXY,
)


async def _wait_file(path: str, label: str) -> str:
    print(f"\n>>> Нужен {label}. Запиши его в файл: {path}", flush=True)
    while True:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                v = f.read().strip()
            try:
                os.remove(path)
            except OSError:
                pass
            if v:
                print(f">>> {label} получен, продолжаю.", flush=True)
                return v
        await asyncio.sleep(2)


async def code_cb():
    return await _wait_file(CODE_FILE, "код подтверждения Telegram")


async def password_cb():
    return await _wait_file(PASSWORD_FILE, "пароль 2FA Telegram")


def random_delay():
    import random
    lo, hi = min(DELAY_MIN, DELAY_MAX), max(DELAY_MIN, DELAY_MAX)
    return lo + random.random() * (hi - lo)


def _bump_delivery(ok):
    """Копит РЕАЛЬНО отправленное за день в delivery_<канал>.json — для честной сводки
    (а не len() очереди). Файл пишет только этот процесс, гонок нет."""
    if not ok:
        return
    key = "tg2" if TG_LABEL.strip().upper() == "TG2" else "tg1"
    try:
        f = os.path.join(BASE, f"delivery_{key}.json")
        try:
            d = json.load(open(f, encoding="utf-8")) or {}
        except Exception:
            d = {}
        day = datetime.datetime.now().strftime("%Y-%m-%d")
        d[day] = int(d.get(day, 0)) + int(ok)
        for k in sorted(d.keys())[:-40]:  # потолок ~40 дней
            del d[k]
        with open(f, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
    except Exception:
        pass


async def broadcast(text, groups, bid=None):
    ok = fail = 0
    for i, gid in enumerate(groups):
        try:
            await client.send_message(int(gid), text)
            ok += 1
            print(f"  [OK]   {i+1}/{len(groups)} -> {gid}", flush=True)
        except Exception as e:
            fail += 1
            print(f"  [FAIL] {i+1}/{len(groups)} -> {gid}: {e}", flush=True)
        if i < len(groups) - 1:
            await asyncio.sleep(random_delay())
    print(f"Telegram-рассылка: успех {ok}, ошибок {fail}", flush=True)
    _bump_delivery(ok)  # РЕАЛЬНО отправленное (для сводки в 22:00)
    if bid:             # факт по ЭТОЙ заявке — max_listener поправит отчёт на реальные цифры
        key = "tg2" if TG_LABEL.strip().upper() == "TG2" else "tg1"
        try:
            with open(os.path.join(BASE, f"bcast_{bid}_{key}.json"), "w", encoding="utf-8") as f:
                json.dump({"ok": ok, "fail": fail, "total": len(groups)}, f)
        except Exception:
            pass
    return {"ok": ok, "fail": fail, "total": len(groups)}


async def handle_broadcast(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "bad json"}, status=400)
    text = (data.get("text") or "").strip()
    groups = data.get("group_ids") or []
    bid = data.get("bid")
    if not text:
        return web.json_response({"error": "empty text"}, status=400)
    if not groups:
        return web.json_response({"error": "no group_ids"}, status=400)
    print(f"\nTelegram: принято в рассылку {len(groups)} групп (отправляю в фоне)", flush=True)
    # Отвечаем сразу, рассылаем в фоне — без таймаута, переживает падение слушателя.
    # Не принимаем, если аккаунт НЕ подключён — иначе отчёт соврёт «отправлено»,
    # а по факту 0 (так было с TG2 при слетевшей сессии).
    if not client.is_connected():
        return web.json_response({"error": "telegram offline", "total": len(groups)}, status=503)
    asyncio.create_task(broadcast(text, groups, bid))
    return web.json_response({"accepted": True, "total": len(groups)})


async def start_bridge():
    app = web.Application()
    app.router.add_post("/broadcast", handle_broadcast)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, BRIDGE_HOST, BRIDGE_PORT)
    await site.start()
    print(f"[{TG_LABEL}] Telegram-мост готов: POST http://{BRIDGE_HOST}:{BRIDGE_PORT}/broadcast", flush=True)


# --- ИИ-автоответчик в личке Telegram (локальная модель) ---
AI_COOLDOWN = float(CONFIG.get("ai", {}).get("max_reply_per_chat_seconds", 20))
_ai_last = {}


async def tg_ai_handler(event):
    if not ai_reply.ai_enabled() or not event.is_private:
        return
    try:
        sender = await event.get_sender()
    except Exception:
        return
    if sender is None or getattr(sender, "bot", False) or getattr(sender, "id", 0) == 777000:
        return  # бот или служебный Telegram
    text = (event.raw_text or "").strip()
    if not text:
        return
    cid = event.chat_id
    now = time.time()
    if now - _ai_last.get(cid, 0) < AI_COOLDOWN:
        return
    # НЕ ведём диалог: подбираем заявку и отдаём контакт менеджера из неё (как на WhatsApp).
    try:
        reply = await asyncio.to_thread(ai_reply.connector_reply, text)
    except Exception as e:
        print("[ai-tg] ошибка подбора заявки:", e, flush=True)
        return
    if not reply:
        return  # молчим — кулдаун НЕ трогаем, иначе «привет» глушил бы следующее «есть кран»
    # Не долбим одного человека одним и тем же текстом (окно ai.repeat_same_reply_hours).
    _ai_key = "tg2" if TG_LABEL.strip().upper() == "TG2" else "tg1"
    if not await asyncio.to_thread(ai_reply.should_send_reply, _ai_key, cid, reply):
        print(f"[ai-tg] тот же ответ уже отправляли в {cid} — молчу", flush=True)
        return
    _ai_last[cid] = now
    try:
        await event.respond(reply)
        print(f"[ai-tg] ответил в {cid}: {reply[:60]!r}", flush=True)
        await client.send_message("me", f"🤖 TG-автоответ (chat {cid})\nВходящее: {text[:150]}\nОтвет: {reply}")
    except Exception as e:
        print("[ai-tg] не удалось отправить:", e, flush=True)


async def main():
    if PROXY:
        print(f"Telegram через прокси: {PROXY_URL}", flush=True)
    await client.start(phone=lambda: PHONE, code_callback=code_cb, password=password_cb)
    me = await client.get_me()
    print(f"[{TG_LABEL}] Telegram подключён: {getattr(me, 'first_name', '')} (id {getattr(me, 'id', '?')})", flush=True)

    if LIST_GROUPS:
        print("\n=== Группы/каналы Telegram (id | название) ===", flush=True)
        async for d in client.iter_dialogs():
            if d.is_group or d.is_channel:
                print(f"{d.id}  |  {d.name}", flush=True)
        await client.disconnect()
        return

    await start_bridge()
    # ИИ-автоответ в личке можно выключить per-аккаунт (TG_AI_DISABLED=1) — например для
    # ЛИЧНОГО аккаунта, чтобы бот не отвечал директору/заказчикам/контактам. Только рассылка.
    ai_disabled = os.environ.get("TG_AI_DISABLED", "").strip() in ("1", "true", "yes")
    if not ai_disabled:
        client.add_event_handler(tg_ai_handler, events.NewMessage(incoming=True))
    state = "выкл (только рассылка)" if ai_disabled else ("вкл" if ai_reply.ai_enabled() else "выкл")
    print(f"[{TG_LABEL}] Telegram-рассыльщик работает. ИИ-автоответ: {state}", flush=True)
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
