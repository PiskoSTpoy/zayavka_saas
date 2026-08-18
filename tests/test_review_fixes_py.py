# -*- coding: utf-8 -*-
"""Правки по итогам состязательного ревью 17.08 (сторона Python).

Ревью нашло в свежих правках 6 подтверждённых дефектов. Здесь закреплены четыре
из них (два «воркерных» — в tests/test_review_fixes.js):

1. Темп внутри пачки был БЫСТРЕЕ, чем просил клиент, и ниже прежнего порога
   WhatsApp: профили (1,3)…(4,7) против запрошенных «5-10, 3-5, 7-12».
   Правка «сделать ритм человечнее» на деле ускоряла рассылку.
2. «Устройство» Telegram-аккаунта вычислялось из account_id на лету, поэтому
   ЛЮБАЯ правка формулы меняла модель телефона у всех живых сессий разом —
   17.08 так вышло дважды за день. Теперь фиксируется в БД при логине, а
   сессиям старше механизма НИЧЕГО не подставляется (пустой device_fp).
3. Ранний выход из цикла догона групп смотрел на `checked`, который считает
   только ЕЩЁ НЕ СОХРАНЁННЫЕ чаты и со второго прохода почти всегда 0 —
   догон крутился полный срок (27 минут у WhatsApp) вместо пары проходов.
4. Демо-скрипт подключался боевой сессией без account_id/device_fp — Telegram
   видел вход того же аккаунта с чужого «устройства».

Запуск: .venv/Scripts/python.exe tests/test_review_fixes_py.py"""
import asyncio
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_revfix.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_revfix")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_dbf = ROOT / "data" / "test_revfix.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform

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
    from app.engine import manager as MGR
    from app.engine import telegram_adapter as TA

    print("── 1. Темп внутри пачки — не быстрее, чем просил клиент ──")
    lo = min(p[0] for p in MGR.IN_BATCH_PROFILES)
    hi = max(p[1] for p in MGR.IN_BATCH_PROFILES)
    check("минимальная пауза не меньше 3с (просили «3-5» как самый быстрый)", lo >= 3)
    check("максимальная в районе 12с (просили «7-12»)", hi <= 12)
    check("профили по-прежнему разные — ритм плавает",
          len(set(MGR.IN_BATCH_PROFILES)) == len(MGR.IN_BATCH_PROFILES))
    check("во всех профилях min < max", all(a < b for a, b in MGR.IN_BATCH_PROFILES))

    print("\n── 2. Устройство Telegram фиксируется в БД, а не считается на лету ──")
    check("есть сериализация профиля", hasattr(TA, "dump_device_fp"))
    check("есть разбор сохранённого профиля", hasattr(TA, "parse_device_fp"))
    prof = TA._device_profile(42)
    raw = TA.dump_device_fp(prof)
    check("профиль сохраняется и читается без потерь", TA.parse_device_fp(raw) == prof)
    check("пустое поле = «ничего не подставлять» (старая сессия)",
          TA.parse_device_fp("") is None and TA.parse_device_fp("мусор") is None)

    # Ключевая гарантия: у сессии БЕЗ сохранённого профиля клиент создаётся
    # с дефолтами Telethon — устройство живой сессии НЕ подменяется задним числом.
    captured = {}
    real_cls = TA.TelegramClient

    class SpyClient:
        def __init__(self, *a, **kw):
            captured.clear()
            captured.update(kw)

    TA.TelegramClient = SpyClient
    try:
        TA.TelegramWorker("", account_id=42, device_fp="")
        check("старая сессия (device_fp пуст) — устройство НЕ навязывается",
              "device_model" not in captured)
        TA.TelegramWorker("", account_id=42, device_fp=raw)
        check("сохранённый профиль применяется дословно",
              captured.get("device_model") == prof[0]
              and captured.get("app_version") == prof[2])
    finally:
        TA.TelegramClient = real_cls

    # Фиксация одноразовая: повторный вызов НЕ меняет уже записанное устройство.
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=1, company_name="Орг")
        tid = t.id
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000000009")
        aid = acc.id
    async with get_session() as s:
        check("у нового аккаунта устройство пустое", await repo.get_device_fp(s, aid) == "")
        await repo.set_device_fp(s, aid, "A|B|C")
    async with get_session() as s:
        check("устройство записалось", await repo.get_device_fp(s, aid) == "A|B|C")
        await repo.set_device_fp(s, aid, "X|Y|Z")
    async with get_session() as s:
        check("повторная запись НЕ перетирает — телефон не меняет модель",
              await repo.get_device_fp(s, aid) == "A|B|C")

    print("\n── 3. Ранний выход из догона: по «список получен», а не по checked ──")
    src = (ROOT / "app" / "engine" / "manager.py").read_text(encoding="utf-8")
    check("import_groups отдаёт размер полученного списка (listed)",
          '"listed": listed' in src)
    check("listed считается ДО фильтрации", "listed += len(groups or [])" in src)
    check("цикл догона смотрит на listed, а не на checked",
          'st.get("listed", 0) > 0' in src)
    check("прежний неверный признак убран", "stable_after_checked" not in src)

    # listed действительно приходит и отличается от checked на повторном проходе
    class FakeW:
        started = True
        async def list_groups(self):
            return [{"group_id": "-901", "title": "Экскаваторы МСК"}]
        async def broadcast(self, *a, **kw):
            return {"ok": 0, "error": 0, "total": 0, "failed": []}

    ENGINE = MGR.ENGINE
    ENGINE._tg_workers[aid] = FakeW()
    ENGINE._acc_tenant[aid] = tid
    st1 = await ENGINE.import_groups(tid, Platform.telegram)
    st2 = await ENGINE.import_groups(tid, Platform.telegram)
    check("первый проход: чат новый — и listed, и checked ненулевые",
          st1["listed"] == 1 and st1["checked"] == 1)
    check("второй проход: checked обнулился (чат уже в БД)", st2["checked"] == 0)
    check("а listed остался — именно по нему видно, что список пришёл",
          st2["listed"] == 1)
    check("значит ранний выход теперь сработает, а раньше — нет",
          st2["listed"] > 0 and st2["checked"] == 0)

    print("\n── 4. Демо-скрипт не подключается «чужим» устройством ──")
    demo = (ROOT / "scripts" / "demo_smart_import.py").read_text(encoding="utf-8")
    check("демо передаёт account_id", "account_id=acc.id" in demo)
    check("демо передаёт сохранённое устройство", "device_fp" in demo)

    print("\n── 5. Переподключение живого TG-аккаунта запускает подбор ──")
    cab = (ROOT / "app" / "tenant" / "client_bot.py").read_text(encoding="utf-8")
    check("для уже поднятого воркера подбор спавнится явно",
          "_tg_workers" in cab and "auto_import_on_connect" in cab)
    check("и именно как настоящее подключение (fresh=True)",
          "Platform.telegram, account_id, fresh=True" in cab)
    check("устройство фиксируется прямо при логине", "set_device_fp" in cab)

    ENGINE._tg_workers.pop(aid, None)
    ENGINE._acc_tenant.pop(aid, None)
    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
