# -*- coding: utf-8 -*-
"""ТРИ ПРАВКИ ОТ 15.08 ПОСЛЕ ЖИВОЙ ЖАЛОБЫ КЛИЕНТА («5 штук уходят в один миг»,
«они видят связку через API»):

1. wa_adapter.py реально кладёт темп (delay) в запрос воркеру — раньше НЕ клал
   вообще, и WhatsApp всегда шёл со своим фиксированным 5-15с, что бы ни было
   настроено в кабинете (JS-сторона проверена отдельно в test_wa_send_delay.js).
2. Темп внутри пачки — свой диапазон на КАЖДУЮ пачку, не одна и та же (1,3)
   константа весь прогон; пауза между пачками — с джиттером ±25%, не идеально
   ровное число секунда-в-секунду.
3. Telegram-клиент выдаёт правдоподобный, РАЗНЫЙ по аккаунтам device-фингерпринт
   вместо дефолта Telethon (который светит номер версии самой библиотеки).

Запуск: .venv/Scripts/python.exe tests/test_pacing_chaos_and_fingerprint.py"""
import asyncio
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_chaosfp.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_chaosfp")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_dbf = ROOT / "data" / "test_chaosfp.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, dispose

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


async def main():
    await init_db()

    print("── 1. wa_adapter.py реально передаёт delay воркеру ──")
    from app import engine
    from app.engine import wa_adapter

    captured = {}

    class FakeWorkerProcess:
        async def post(self, path, body):
            captured["path"] = path
            captured["body"] = body
            return {"accepted": True, "total": len(body.get("group_ids", [])), "batch_id": "b1"}

        async def get(self, path, params):
            return {"done": True, "ok": 2, "error": 0, "failed": [], "sent": []}

    orig_worker = wa_adapter.WORKER
    wa_adapter.WORKER = FakeWorkerProcess()
    try:
        acc = wa_adapter.WaAccount(account_id=42)
        await acc.broadcast("текст", ["g1", "g2"], delay=(3, 7))
    finally:
        wa_adapter.WORKER = orig_worker

    check("запрос ушёл на /send", captured.get("path") == "/send")
    body = captured.get("body") or {}
    check("delay_min_ms передан и переведён в мс (3с → 3000)",
          body.get("delay_min_ms") == 3000)
    check("delay_max_ms передан и переведён в мс (7с → 7000)",
          body.get("delay_max_ms") == 7000)

    print("\n── 2. Хаотичный темп: пул профилей и джиттер паузы ──")
    from app.engine import manager as MGR

    check("профилей темпа внутри пачки больше одного (не константа)",
          len(MGR.IN_BATCH_PROFILES) > 1)
    check("все профили — валидные пары (min < max), в разумных пределах",
          all(0 < lo < hi <= 15 for lo, hi in MGR.IN_BATCH_PROFILES))
    check("профили РАЗНЫЕ между собой — иначе пул не даёт разнообразия",
          len(set(MGR.IN_BATCH_PROFILES)) == len(MGR.IN_BATCH_PROFILES))
    check("джиттер паузы задан и осмысленный (доля от 0 до 1)",
          0 < MGR.PAUSE_JITTER < 1)

    # За разумное число попыток должно попасться больше одного профиля —
    # иначе random.choice был бы декорацией, а не реальной вариативностью.
    import random
    seen = {random.choice(MGR.IN_BATCH_PROFILES) for _ in range(200)}
    check("за 200 попыток встретилось больше одного профиля", len(seen) > 1)

    # Джиттер паузы реально сдвигает число, а не только для вида объявлен.
    pause_sec = 60
    samples = [pause_sec * random.uniform(1 - MGR.PAUSE_JITTER, 1 + MGR.PAUSE_JITTER)
              for _ in range(200)]
    check("джиттер даёт разброс вокруг настроенного значения (не всегда ровно 60)",
          len(set(round(s) for s in samples)) > 5)
    check("джиттер не улетает далеко за объявленную долю",
          all(pause_sec * (1 - MGR.PAUSE_JITTER) - 1 <= s <= pause_sec * (1 + MGR.PAUSE_JITTER) + 1
              for s in samples))

    print("\n── 3. Telegram device-фингерпринт: разный и стабильный по аккаунту ──")
    from app.engine import telegram_adapter as TA

    p1 = TA._device_profile(101)
    p1_again = TA._device_profile(101)
    p2 = TA._device_profile(202)
    check("профиль стабилен для одного и того же account_id", p1 == p1_again)
    check("профиль отличается у разных аккаунтов (не одна строка на все)",
          p1 != p2)
    check("ни один профиль не выдаёт версию библиотеки Telethon как app_version",
          all(TA._device_profile(i)[2] != __import__("telethon").__version__
              for i in range(len(TA._DEVICE_PROFILES) * 2)))
    check("профилей несколько, не один фиксированный на всех",
          len(TA._DEVICE_PROFILES) > 1)

    # _new_client и TelegramWorker реально ПРОКИДЫВАЮТ профиль в TelegramClient,
    # а не просто держат функцию сбоку неиспользуемой.
    captured_kwargs = {}
    real_client_cls = TA.TelegramClient

    class SpyClient:
        def __init__(self, *a, **kw):
            captured_kwargs.update(kw)
        def session():   # не должен вызываться в этом тесте
            raise AssertionError

    TA.TelegramClient = SpyClient
    try:
        TA._new_client(account_id=101)
        check("_new_client передаёт device_model в TelegramClient",
              captured_kwargs.get("device_model") == p1[0])
        check("_new_client передаёт system_version", captured_kwargs.get("system_version") == p1[1])
        check("_new_client передаёт app_version", captured_kwargs.get("app_version") == p1[2])

        # ПОСЛЕ РЕВЬЮ 17.08 воркер больше НЕ вычисляет профиль из account_id: он
        # берёт СОХРАНЁННЫЙ в БД device_fp. Иначе правка формулы в коде меняла бы
        # «модель телефона» у всех живых сессий разом (так и вышло дважды за
        # день). Подробности и фиксация — tests/test_review_fixes_py.py.
        captured_kwargs.clear()
        TA.TelegramWorker("", account_id=202, device_fp=TA.dump_device_fp(p2))
        check("TelegramWorker применяет СОХРАНЁННЫЙ профиль",
              captured_kwargs.get("device_model") == p2[0]
              and captured_kwargs.get("app_version") == p2[2])
        captured_kwargs.clear()
        TA.TelegramWorker("", account_id=202, device_fp="")
        check("а без сохранённого — ничего не навязывает (старая сессия)",
              "device_model" not in captured_kwargs)
    finally:
        TA.TelegramClient = real_client_cls

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
