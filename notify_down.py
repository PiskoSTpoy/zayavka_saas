# -*- coding: utf-8 -*-
"""
Разовое уведомление в ОТДЕЛЬНОГО бота-сторожа (@projectsconrol_bot, просьба
04.08), что основной бот-кабинет упал/завис.

Дёргается СТОРОЖЕМ (zayavka_watchdog.vbs) в момент, когда он обнаруживает
проблему (протухший пульс движка / супервизор не запущен) — ДО того, как
запускает восстановление. Уведомление идёт через ОТДЕЛЬНОГО бота, а не через
клиентский кабинет — если кабинет и есть то, что упало, слать алерт через него
же бессмысленно.

Не завязан на app.db/app.repo (в отличие от первой версии) — WATCHDOG_BOT_TOKEN
и WATCHDOG_CHAT_ID берутся напрямую из .env, без похода в БД. Так уведомление
работает, даже если сама база в этот момент недоступна/заблокирована.

Cooldown 10 минут на тип причины — если проблема повторяется каждую минуту
(например супервизор не может подняться), не заваливаем владельца пушами.

Запуск: .venv/Scripts/python.exe notify_down.py "<причина простоя>"
"""
from __future__ import annotations

import hashlib
import os
import sys
import time
import urllib.error
import urllib.request
import json

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import config  # noqa: E402

_COOLDOWN_SEC = 600
_STAMP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "_watchdog_notify")


def _cooldown_key(reason: str) -> str:
    return hashlib.md5(reason.encode("utf-8")).hexdigest()[:12]


def _on_cooldown(reason: str) -> bool:
    """True — то же событие недавно уже отправляли, не спамим повторно."""
    try:
        os.makedirs(_STAMP_DIR, exist_ok=True)
        stamp_path = os.path.join(_STAMP_DIR, _cooldown_key(reason) + ".ts")
        now = time.time()
        if os.path.exists(stamp_path):
            last = float((open(stamp_path, encoding="utf-8").read() or "0").strip())
            if now - last < _COOLDOWN_SEC:
                return True
        with open(stamp_path, "w", encoding="utf-8") as f:
            f.write(str(now))
    except Exception:
        pass  # сбой учёта кулдауна не должен мешать самому уведомлению
    return False


def _send(token: str, chat_id: int, text: str) -> None:
    """Прямой HTTP-запрос к Bot API — БЕЗ aiogram/asyncio: сторожу нужен минимум
    зависимостей и минимум времени на запуск, это же не боевой поллинг."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({
        "chat_id": chat_id, "text": text, "parse_mode": "HTML",
    }).encode("utf-8")
    req = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            if resp.status != 200:
                print(f"notify_down: Telegram ответил {resp.status}: {body}", file=sys.stderr)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        print(f"notify_down: HTTP {e.code}: {body}", file=sys.stderr)
    except Exception as e:
        print(f"notify_down: не удалось отправить: {e}", file=sys.stderr)


def main() -> None:
    reason = sys.argv[1] if len(sys.argv) > 1 else "неизвестная причина"
    if not config.WATCHDOG_BOT_TOKEN:
        print("notify_down: WATCHDOG_BOT_TOKEN пуст в .env — некому слать.", file=sys.stderr)
        return
    if not config.WATCHDOG_CHAT_ID:
        print("notify_down: WATCHDOG_CHAT_ID пуст в .env — пришлите /start "
              "@projectsconrol_bot и впишите ваш chat_id.", file=sys.stderr)
        return
    if _on_cooldown(reason):
        return
    text = (
        f"🔴 <b>Бот-кабинет упал или завис.</b>\n\n"
        f"Причина: {reason}\n\n"
        f"Сторож уже перезапускает автоматически — обычно занимает до минуты. "
        f"Если через пару минут кабинет по-прежнему не отвечает — проверьте вручную."
    )
    _send(config.WATCHDOG_BOT_TOKEN, config.WATCHDOG_CHAT_ID, text)


if __name__ == "__main__":
    main()
