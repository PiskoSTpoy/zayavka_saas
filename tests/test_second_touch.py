# -*- coding: utf-8 -*-
"""ВТОРОЕ КАСАНИЕ ХОЛОДНОЙ РАССЫЛКИ.

Замысел (план роста, ночь на 12.08): человек прочитал холодное сообщение и
забыл. Напомнить о себе нам сейчас нечем — contacted_at просто закрывает
контакт навсегда после одного письма. Второе касание через несколько дней даёт
сопоставимый отклик с первым и стоит ноль.

Границы, которые важнее самой фичи:
  • третьего касания нет вообще — два сообщения это предложение, дальше
    навязчивость, за которую блокируют номер;
  • напоминание уходит ДРУГИМ текстом, а не повтором первого;
  • новые контакты идут раньше напоминаний: свежий лид ценнее;
  • выключено (0 дней) — рассылка ведёт себя ровно как раньше.

Запуск: .venv/Scripts/python.exe tests/test_second_touch.py"""
import asyncio
import datetime as dt
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_touch2.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_touch2")
os.environ["ADMIN_TG_IDS"] = ""
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_touch2.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus, MaxLead
from app.engine.manager import ENGINE

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


class Sender:
    def __init__(self):
        self.started = self._started = True
        self.sent = []          # (peer, text)

    async def fetch_senders(self, *a, **k): return []
    async def list_groups(self): return []
    async def send_dm(self, peer, text):
        self.sent.append((peer, text))
        return True
    async def stop(self): self.started = self._started = False


async def age_lead(lead_id: int, days: int, touches: int = 1):
    """Состарить контакт: как будто писали `days` дней назад."""
    when = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    async with get_session() as s:
        l = await s.get(MaxLead, lead_id)
        l.contacted_at = when
        l.last_touch_at = when
        l.touch_count = touches


async def main():
    await init_db()
    ENGINE.LEAD_DM_PAUSE = (0, 0)

    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=810, company_name="Второе касание")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_client_bot(s, tid, "1:AAA", "touch_bot")
        acc = await repo.add_account(s, tid, Platform.max, "+70000008101")
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        await repo.set_lead_outreach_account_id(s, tid, aid)
        await repo.set_lead_daily_cap(s, tid, 50)
        old = await repo.upsert_max_lead(s, tid, "old1", "Давний", "c", "Чат",
                                         "текст", 5, platform=Platform.max)
        fresh = await repo.upsert_max_lead(s, tid, "new1", "Новый", "c", "Чат",
                                           "текст", 5, platform=Platform.max)
    async with get_session() as s:
        rows = {l.external_id: l.id for l in await repo.list_max_leads(s, tid)}
    old_id, new_id = rows["old1"], rows["new1"]

    w = Sender()
    ENGINE._max_workers[aid] = w
    ENGINE._acc_tenant[aid] = tid

    print("── 1. Выключено (0 дней) — напоминаний нет ──")
    await age_lead(old_id, days=30)
    async with get_session() as s:
        check("настройка по умолчанию выключена",
              await repo.get_second_touch_days(s) == 0)
        check("список на второе касание пуст",
              await repo.leads_for_second_touch(s, tid, 0) == [])
    await ENGINE.max_run_lead_pipeline(tid)
    check("давнему НЕ написали повторно",
          all("Давний" not in p for p, _ in w.sent) or len(w.sent) == 1)
    check("новому написали один раз", len(w.sent) == 1)
    first_text = w.sent[0][1]

    print("\n── 2. Включили 5 дней — напоминание уходит ──")
    async with get_session() as s:
        await repo.set_second_touch_days(s, 5)
    async with get_session() as s:
        due = await repo.leads_for_second_touch(s, tid, 5)
    check("давний контакт попал в список", [l.id for l in due] == [old_id])

    w.sent.clear()
    await ENGINE.max_run_lead_pipeline(tid)
    check("напоминание отправлено", len(w.sent) == 1)
    second_text = w.sent[0][1] if w.sent else ""
    check("текст напоминания ОТЛИЧАЕТСЯ от первого письма",
          bool(second_text) and second_text != first_text)
    check("в напоминании сказано, что уже писали", "писал вам" in second_text)
    check("нет приветствия «вижу вас в чатах» — знакомство уже было",
          "вижу вас в чатах" not in second_text)
    check("оставлен выход: «скажите — не побеспокою»",
          "не побеспокою" in second_text)

    print("\n── 3. Третьего касания не бывает ──")
    async with get_session() as s:
        l = await s.get(MaxLead, old_id)
        check("счётчик касаний стал 2", l.touch_count == 2)
    await age_lead(old_id, days=30, touches=2)
    async with get_session() as s:
        due2 = await repo.leads_for_second_touch(s, tid, 5)
    check("в список на напоминание больше не попадает", due2 == [])
    w.sent.clear()
    await ENGINE.max_run_lead_pipeline(tid)
    check("третьего сообщения не ушло", w.sent == [])

    print("\n── 4. Слишком рано — не напоминаем ──")
    async with get_session() as s:
        early = await repo.upsert_max_lead(s, tid, "early1", "Вчерашний", "c", "Чат",
                                           "текст", 3, platform=Platform.max)
        rows2 = {l.external_id: l.id for l in await repo.list_max_leads(s, tid)}
    await age_lead(rows2["early1"], days=1, touches=1)
    async with get_session() as s:
        due3 = await repo.leads_for_second_touch(s, tid, 5)
    check("написанный вчера ждёт своей очереди", due3 == [])

    print("\n── 5. Первое касание считается корректно ──")
    async with get_session() as s:
        fresh_row = await s.get(MaxLead, new_id)
    check("у нового контакта ровно одно касание", fresh_row.touch_count == 1)
    check("дата первого касания сохранена", fresh_row.contacted_at is not None)
    check("дата последнего касания тоже", fresh_row.last_touch_at is not None)

    print("\n── 6. Текст напоминания можно поменять ──")
    async with get_session() as s:
        await repo.set_second_touch_text(s, "Свой текст напоминания: {bot}")
        got = await repo.get_second_touch_text(s)
    check("новый текст сохранён", got.startswith("Свой текст"))

    ENGINE._max_workers.pop(aid, None)
    ENGINE._acc_tenant.pop(aid, None)
    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
