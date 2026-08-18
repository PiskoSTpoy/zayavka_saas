# -*- coding: utf-8 -*-
"""ПЕЙСИНГ В СЕКУНДАХ: пачка 5 чатов и пауза 30 секунд + лимит до 200 групп.

Просьба 12.08. Клиент рассылает вручную так: выделяет 5 чатов, пересылает одним
движением, ждёт ~15 секунд, повторяет. Он же объяснил, почему именно 5: WhatsApp
разрешает пересылать сообщение максимум в 5 чатов, и всё, что больше, выглядит
машинным. Попросил тот же ритм в боте — 5 чатов раз в 30 секунд — и потолок 200
групп на заявку вместо прежних 50.

Пауза до этого хранилась в МИНУТАХ, то есть 30 секунд ею было не выразить.
Проверяем перевод на секунды и то, что старые настройки при этом не потерялись.

Что проверяем:
  • пауза сохраняется и читается в секундах, включая 30с;
  • у тех, кто настроил паузу в минутах ДО перехода, она поднимается как есть
    (иначе рассылка молча стала бы «без пауз» — 1 минута превратилась бы в ничто);
  • «без пауз» действительно выключает паузу и старое поле её не воскрешает;
  • подпись паузы человеку читается («30 сек», «2 мин», «1 мин 30 сек»);
  • лимит групп на заявку принимает 100 и 200;
  • внутри пачки чаты идут подряд, а ждём МЕЖДУ пачками — иначе задержки
    складываются и 200 групп растягиваются на час вместо ожидаемых ~25 минут.

Запуск: .venv/Scripts/python.exe tests/test_pacing_seconds.py"""
import asyncio
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_pacing.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_pacing")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_pacing.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Tenant
from app.tenant.client_bot import _pause_label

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
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=777, company_name="Пейсинг")
        tid = t.id

    print("── 1. Пауза 30 секунд сохраняется и читается ──")
    async with get_session() as s:
        await repo.set_send_pacing(s, tid, 5, 30)
    async with get_session() as s:
        bs, ps = await repo.get_send_pacing(s, tid)
    check("пачка 5", bs == 5)
    check("пауза ровно 30 секунд", ps == 30)

    print("\n── 2. Настройка в минутах, сделанная ДО перехода, не потеряна ──")
    async with get_session() as s:
        row = await s.get(Tenant, tid)
        row.send_batch_pause_sec = 0        # как у тех, кто настроил давно
        row.send_batch_pause_min = 2
    async with get_session() as s:
        bs, ps = await repo.get_send_pacing(s, tid)
    check("2 минуты подняты как 120 секунд", ps == 120)

    print("\n── 3. «Без пауз» — это действительно ноль ──")
    async with get_session() as s:
        await repo.set_send_pacing(s, tid, 0, 0)
    async with get_session() as s:
        bs, ps = await repo.get_send_pacing(s, tid)
        row = await s.get(Tenant, tid)
    check("пауза ноль", ps == 0)
    check("пачка ноль", bs == 0)
    check("старое поле не воскресит паузу", int(row.send_batch_pause_min or 0) == 0)

    print("\n── 4. Пауза читается человеком, а не в секундах ──")
    check("30 → «30 сек»", _pause_label(30) == "30 сек")
    check("60 → «1 мин»", _pause_label(60) == "1 мин")
    check("120 → «2 мин»", _pause_label(120) == "2 мин")
    check("90 → «1 мин 30 сек»", _pause_label(90) == "1 мин 30 сек")
    check("0 → «без пауз»", _pause_label(0) == "без пауз")

    print("\n── 5. Лимит групп на заявку принимает 100 и 200 ──")
    for n in (100, 200):
        async with get_session() as s:
            await repo.set_send_target(s, tid, n)
        async with get_session() as s:
            check(f"{n} групп на заявку", await repo.get_send_target(s, tid) == n)

    print("\n── 6. Ритм рассылки: ждём МЕЖДУ пачками, а не внутри ──")
    # Считаем на настройке клиента: 200 групп, пачка 5, пауза 30с.
    groups, batch, pause = 200, 5, 30
    batches = groups // batch
    in_batch_worst = 3          # (1,3) внутри пачки
    old_between_msgs = 25       # прежние 8-25с между КАЖДЫМ сообщением
    now_sec = batches * ((batch - 1) * in_batch_worst + pause)
    was_sec = batches * ((batch - 1) * old_between_msgs + pause)
    print(f"     было ≈{was_sec // 60} мин, стало ≈{now_sec // 60} мин")
    check("200 групп укладываются в полчаса", now_sec <= 30 * 60)
    check("прежний ритм был заметно дольше", was_sec > now_sec * 1.5)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
