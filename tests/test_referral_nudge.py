# -*- coding: utf-8 -*-
"""НАПОМИНАНИЕ О РЕФЕРАЛЬНОЙ ПРОГРАММЕ В ПРАВИЛЬНЫЙ МОМЕНТ.

Замысел (план роста, ночь на 12.08). Программа работает и платит 30% с оплат
приведённого клиента, но знают о ней только те, кто сам залез в меню. Напоминаем
один раз — когда человек уже неделю пользуется сервисом и видел свои цифры.
Раньше это просьба к незнакомцу, позже — про нас уже забыли.

Границы:
  • МОЛЧУНАМ НЕ ПИШЕМ. Предлагать «порекомендуйте нас» тому, кто ни разу ничего
    не разослал, — верный способ получить обратный эффект;
  • ровно один раз за всё время, а не каждую неделю;
  • слишком новым конторам не пишем — они ещё ничего не поняли про сервис;
  • выключено по умолчанию (0 дней).

Запуск: .venv/Scripts/python.exe tests/test_referral_nudge.py"""
import asyncio
import datetime as dt
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_refnudge.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_refnudge")
os.environ["ADMIN_TG_IDS"] = ""
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_refnudge.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Tenant
from app.engine.manager import ENGINE
from app.tenant import runner as RUNNER_MOD

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


sent_messages = []


class FakeRunner:
    async def send_to_tenant_owner(self, tenant_id, text):
        sent_messages.append((tenant_id, text))
        return True


async def make_tenant(name, owner, days_old, requests=0):
    """Контора с ботом, «прожившая» days_old дней и сделавшая N заявок."""
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=owner, company_name=name)
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_client_bot(s, tid, f"{owner}:AAA", f"bot_{owner}")
        row = await s.get(Tenant, tid)
        row.bot_created_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_old)
        for i in range(requests):
            r = await repo.record_request(s, tid, manager_tg_id=owner,
                                          source_account_id=None,
                                          source_chat_id=f"bot:{owner}",
                                          message_id=f"{owner}-{i}", kind="Заявка",
                                          categories="Кран", groups_planned=10)
            if r:
                r.groups_delivered = 10
    return tid


async def main():
    await init_db()
    RUNNER_MOD.RUNNER = FakeRunner()
    RUNNER_MOD.MAIN_BOT_USERNAME = "rosilkabotglavniy_bot"

    active = await make_tenant("Активная", 1001, days_old=10, requests=5)
    silent = await make_tenant("Молчун", 1002, days_old=10, requests=0)
    fresh = await make_tenant("Новичок", 1003, days_old=1, requests=3)

    print("── 1. Выключено по умолчанию ──")
    async with get_session() as s:
        check("настройка = 0 дней", await repo.get_referral_nudge_days(s) == 0)
        check("список пуст", await repo.tenants_due_referral_nudge(s, 0) == [])
    check("рассылка напоминаний ничего не делает",
          await ENGINE.send_referral_nudges() == 0)
    check("сообщений не было", sent_messages == [])

    print("\n── 2. Включили 7 дней: пишем только тем, кто работает ──")
    async with get_session() as s:
        await repo.set_referral_nudge_days(s, 7)
    async with get_session() as s:
        due = await repo.tenants_due_referral_nudge(s, 7)
    ids = {t.id for t in due}
    check("активная контора в списке", active in ids)
    check("МОЛЧУНУ не предлагаем", silent not in ids)
    check("новичку (1 день) рано", fresh not in ids)

    n = await ENGINE.send_referral_nudges()
    check("отправлено ровно одно напоминание", n == 1)
    check("ушло активной конторе", sent_messages and sent_messages[0][0] == active)
    txt = sent_messages[0][1] if sent_messages else ""
    check("показали ЕГО собственные цифры", "5 заявок" in txt)
    check("и сколько это сообщений", "50 сообщени" in txt or "в 50" in txt)
    check("назван процент", f"{repo.REFERRAL_PERCENT}%" in txt)
    check("дана личная ссылка", f"start=ref_{active}" in txt)

    print("\n── 3. Второй раз не пишем ──")
    sent_messages.clear()
    n2 = await ENGINE.send_referral_nudges()
    check("повторного напоминания нет", n2 == 0 and sent_messages == [])
    async with get_session() as s:
        check("отметка об отправке сохранена",
              await repo.referral_nudge_sent(s, active) is True)

    print("\n── 4. Молчун заработал — теперь ему можно ──")
    async with get_session() as s:
        r = await repo.record_request(s, silent, manager_tg_id=1002,
                                      source_account_id=None,
                                      source_chat_id="bot:1002", message_id="s-1",
                                      kind="Заявка", categories="Трал",
                                      groups_planned=7)
        if r:
            r.groups_delivered = 7
    sent_messages.clear()
    n3 = await ENGINE.send_referral_nudges()
    check("бывшему молчуну написали", n3 == 1)
    check("именно ему", sent_messages and sent_messages[0][0] == silent)

    print("\n── 5. Новичок дождался своей недели ──")
    async with get_session() as s:
        row = await s.get(Tenant, fresh)
        row.bot_created_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=8)
    sent_messages.clear()
    n4 = await ENGINE.send_referral_nudges()
    check("теперь написали и ему", n4 == 1 and sent_messages[0][0] == fresh)

    print("\n── 6. Выключили — снова тишина ──")
    async with get_session() as s:
        await repo.set_referral_nudge_days(s, 0)
        newbie = await repo.create_tenant(s, owner_tg_id=1004, company_name="Ещё одна")
        await repo.set_client_bot(s, newbie.id, "1004:A", "bot_1004")
    sent_messages.clear()
    check("при выключенной настройке ничего не уходит",
          await ENGINE.send_referral_nudges() == 0 and sent_messages == [])

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
