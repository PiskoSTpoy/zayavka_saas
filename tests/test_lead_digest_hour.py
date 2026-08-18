# -*- coding: utf-8 -*-
"""ДАЙДЖЕСТ КОНТАКТОВ УХОДИТ В 19:00 И САМ НИКОМУ НЕ ПИШЕТ.

Просьба владельца 13.08: «можно начать ближе к 7 вечера рассылать людям из чатов».
Дайджест жил в общем блоке 22:00 вместе со сводкой по заявкам — к этому часу
владелец уже не сидит за перепиской, а холодное сообщение, отправленное в 19,
читают в тот же вечер.

Что здесь сторожим — ровно две вещи:
  1) дайджест переехал на свой час (19) и на свою отметку, а сводка по заявкам
     осталась в 22:00 (это разные адресаты: сводка — клиенту, дайджест — владельцу
     сервиса);
  2) САМ ПО СЕБЕ ДАЙДЖЕСТ НЕ ОТПРАВЛЯЕТ ЛЮДЯМ НИ ОДНОГО СООБЩЕНИЯ. Это решение
     10.08: до него вечером срабатывал _lead_pipeline_reported и слал холодные
     сообщения с личного номера владельца без спроса. Перенос часа — не повод
     вернуть автоотправку, и если кто-то вернёт, тест упадёт.

Запуск: .venv/Scripts/python.exe tests/test_lead_digest_hour.py"""
import asyncio
import os
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_leadhour.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_leadhour")
os.environ["ADMIN_TG_IDS"] = "6171573474"
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
os.environ.setdefault("REGISTRAR_BOT_TOKEN", "1:AA")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_dbf = ROOT / "data" / "test_leadhour.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform
from app.registrar import bot as RB

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


ME = 6171573474
CLIENT = 1981260522


async def main():
    await init_db()
    from app.engine import manager as M

    print("── 1. Час дайджеста ──")
    check("LEAD_DIGEST_HOUR = 19", M.LEAD_DIGEST_HOUR == 19)
    check("сводка по заявкам осталась в 22", M.DAILY_REPORT_HOUR == 22)
    check("дайджест раньше вечерней сводки", M.LEAD_DIGEST_HOUR < M.DAILY_REPORT_HOUR)

    print("\n── 2. Планировщик: дайджест вышел из блока 22:00 ──")
    src = (ROOT / "app" / "engine" / "manager.py").read_text(encoding="utf-8")
    loop_src = src[src.index("async def _background_loop") if "async def _background_loop" in src
                   else src.index("DAILY_REPORT_HOUR)"):]
    # Блок 22:00 начинается с проверки DAILY_REPORT_HOUR и идёт до except.
    blk = re.search(r"hour >= DAILY_REPORT_HOUR\)(.*?)except asyncio\.CancelledError",
                    src, re.S)
    check("блок 22:00 найден в исходнике", blk is not None)
    check("в блоке 22:00 дайджеста контактов больше нет",
          blk and "daily_lead_digest_all()" not in blk.group(1))
    check("в блоке 22:00 осталась сводка по заявкам",
          blk and "_daily_manager_digest()" in blk.group(1))
    dig = re.search(r"hour >= LEAD_DIGEST_HOUR\)(.{0,600})", src, re.S)
    check("дайджест вызывается из блока LEAD_DIGEST_HOUR",
          dig and "daily_lead_digest_all()" in dig.group(1))
    check("у дайджеста своя суточная отметка (не daily_report.txt)",
          'lead_digest_stamp = os.path.join(_STATE_DIR, "lead_digest.txt")' in src)
    check("дайджест не обгоняет сбор контактов (условие на leads_stamp)",
          dig and "_stamp_read(leads_stamp) == today" in
          src[src.index("hour >= LEAD_DIGEST_HOUR") - 500:src.index("hour >= LEAD_DIGEST_HOUR")])

    print("\n── 3. Дайджест САМ никому холодных сообщений не шлёт ──")
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=CLIENT, company_name="Клиент")
        tid = t.id
        await repo.set_client_bot(s, tid, "111:AAA", "c_bot")   # обход идёт по конторам с кабинетом
        for i in range(4):
            await repo.upsert_max_lead(
                s, tid, external_id=f"u{i}", display_name=f"Иван {i}",
                source_chat_id="c1", source_chat_title="Чат",
                sample_text="нужен экскаватор", msg_count=2, platform=Platform.max)

    to_people: list = []
    ENGINE = M.ENGINE

    async def boom(tenant_id):
        to_people.append(tenant_id)
        return {"offers_sent": 999}

    ENGINE.max_run_lead_pipeline = boom          # если дёрнут — сразу видно

    sent: list = []

    class _MainBot:
        async def send_document(self, chat_id, doc, caption="", reply_markup=None, **k):
            sent.append((chat_id, caption, reply_markup))

        async def send_message(self, chat_id, text, **k):
            sent.append((chat_id, text, None))

    RB.set_main_bot(_MainBot())
    try:
        res = await ENGINE.daily_lead_digest_all()
    finally:
        RB.set_main_bot(None)

    check("дайджест доставлен", res.get("delivered") == 1)
    check("ЛЮДЯМ не ушло ни одного холодного сообщения", to_people == [])
    check("владелец сервиса получил выгрузку", sent and sent[0][0] == ME)
    btns = []
    if sent and sent[0][2] is not None:
        btns = [b.callback_data for row in sent[0][2].inline_keyboard for b in row]
    check("и кнопку «Разослать» — отправка только по ней",
          any(str(d).startswith("leadsend:") for d in btns))
    check("рядом кнопка отказа", any(str(d).startswith("leadskip:") for d in btns))

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
