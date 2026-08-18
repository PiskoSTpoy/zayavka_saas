# -*- coding: utf-8 -*-
"""ТИХИЕ ЧАСЫ: ночная заявка ждёт утра, а не будит чаты.

Замысел (план роста, ночь на 12.08): сейчас заявка уходит в любое время суток,
в том числе в два ночи. Люди в чатах спят, откликов всё равно нет, а раздражение
и жалобы копятся — именно за ночной шум чаще всего блокируют номер. При этом
менеджеру удобно занести заявку сразу, как узнал.

Границы:
  • выключено по умолчанию — рассылка ведёт себя ровно как раньше;
  • заявка НЕ теряется: лежит в БД и переживает перезапуск бота;
  • утром уходит ОДИН раз, повторный тик её не дублирует;
  • менеджеру сразу говорят, во сколько она уйдёт, и дают отменить;
  • сбой проверки тихих часов не съедает заявку — рассылаем сразу.

Запуск: .venv/Scripts/python.exe tests/test_quiet_hours.py"""
import asyncio
import datetime as dt
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_quiet.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_quiet")
os.environ["ADMIN_TG_IDS"] = ""
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_quiet.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus, DelayedRequest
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


class Worker:
    def __init__(self):
        self.started = self._started = True
        self.sent = []

    async def list_groups(self): return []
    async def broadcast(self, text, gids, delay=(0, 0)):
        self.sent.append((text, list(gids)))
        return {"ok": len(gids), "error": 0, "failed": [], "total": len(gids)}
    async def stop(self): self.started = self._started = False



async def wait_sent(worker, count=1, timeout=8.0):
    """Дождаться фактической рассылки, а не спать вслепую.

    Рассылка идёт фоновой задачей. Фиксированный sleep — это гонка: стоит пути
    стать чуть длиннее, и тест падает на ровном месте (ровно это случилось с
    test_round3_fixes 12.08).
    """
    end = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < end:
        if len(worker.sent) >= count:
            return True
        await asyncio.sleep(0.05)
    return False


async def main():
    await init_db()

    print("── 1. Расчёт окна: полночь не ломает логику ──")
    # 22:00 → 08:00 — окно через полночь, самый частый случай
    night = dt.datetime(2026, 8, 12, 2, 30, tzinfo=dt.timezone.utc)   # 02:30 «местных»
    day = dt.datetime(2026, 8, 12, 14, 0, tzinfo=dt.timezone.utc)
    check("02:30 внутри окна 22→8", repo.in_quiet_hours(22, 8, night) is True)
    check("14:00 вне окна 22→8", repo.in_quiet_hours(22, 8, day) is False)
    check("01:00 внутри окна 1→6",
          repo.in_quiet_hours(1, 6, dt.datetime(2026, 8, 12, 1, 30,
                                                tzinfo=dt.timezone.utc)) is True)
    check("07:00 вне окна 1→6",
          repo.in_quiet_hours(1, 6, dt.datetime(2026, 8, 12, 7, 0,
                                                tzinfo=dt.timezone.utc)) is False)
    check("одинаковые границы = выключено", repo.in_quiet_hours(0, 0, night) is False)
    check("одинаковые границы (8,8) тоже выключено", repo.in_quiet_hours(8, 8, night) is False)

    nxt = repo.next_send_time(8, night)
    check("время отправки посчитано в будущем", nxt > (night - dt.timedelta(hours=3)))

    print("\n── 2. Выключено по умолчанию — заявка уходит сразу ──")
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=900, company_name="Тихая контора")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_client_bot(s, tid, "1:AAA", "quiet_bot")
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000009001")
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        for i in range(3):
            await repo.add_group(s, tid, Platform.telegram, f"-200{i}", f"чат {i}",
                                 account_id=aid)
        await repo.set_source(s, tid, Platform.telegram, "-999001", "Источник")
        q = await repo.get_quiet_hours(s, tid)
    check("тихие часы по умолчанию выключены", q == (0, 0))

    w = Worker()
    ENGINE._tg_workers = {aid: w}
    ENGINE._acc_tenant[aid] = tid
    replies = []
    async def _notify(text): replies.append(text)

    await ENGINE.handle_request(tid, -999001, 501, "#заявка Кран 25 тонн на завтра",
                                notify=_notify)
    check("заявка разослана сразу", await wait_sent(w))
    async with get_session() as s:
        check("в очереди пусто", await repo.pending_delayed(s, tid) == [])

    print("\n── 3. Включили тихие часы: ночная заявка ждёт ──")
    async with get_session() as s:
        # окно на ВСЕ сутки: тест не должен зависеть от того, когда его запустили
        await repo.set_quiet_hours(s, tid, 0, 23)
    w.sent.clear(); replies.clear()
    res = await ENGINE.handle_request(tid, -999001, 502, "#заявка Ночной экскаватор",
                                      notify=_notify)
    check("рассылка не пошла", w.sent == [])
    check("движок сообщил причину", res.get("reason") == "quiet_hours")
    check("менеджеру ответили про тихие часы",
          any("тихие часы" in r.lower() for r in replies))
    check("и сказали, во сколько уйдёт",
          any("разошлю сам в" in r for r in replies))
    async with get_session() as s:
        queued = await repo.pending_delayed(s, tid)
    check("заявка легла в очередь", len(queued) == 1)
    check("текст сохранён целиком", queued and "Ночной экскаватор" in queued[0].text)
    check("сохранён автор и источник",
          queued and queued[0].chat_id == "-999001" and queued[0].message_id == "502")

    print("\n── 4. Утро наступило — уходит ровно один раз ──")
    async with get_session() as s:
        row = (await repo.pending_delayed(s, tid))[0]
        r = await s.get(DelayedRequest, row.id)
        r.send_after = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
        row_id = row.id
    async with get_session() as s:
        await repo.set_quiet_hours(s, tid, 0, 0)   # утро: окно закончилось
    w.sent.clear()
    n = await ENGINE.flush_delayed_requests()
    check("отложенная заявка разослана", n == 1 and await wait_sent(w))
    check("ушёл именно ночной текст",
          any("Ночной экскаватор" in t for t, _ in w.sent))
    w.sent.clear()
    n2 = await ENGINE.flush_delayed_requests()
    await asyncio.sleep(0.5)          # даём шанс ошибочной повторной отправке проявиться
    check("повторный проход НЕ отправляет её снова", n2 == 0 and w.sent == [])
    async with get_session() as s:
        done = await s.get(DelayedRequest, row_id)
    check("строка помечена отправленной", done.sent_at is not None)
    check("в очереди больше не числится",
          await _empty_queue(tid))

    print("\n── 5. Менеджер может отменить перенос ──")
    async with get_session() as s:
        await repo.set_quiet_hours(s, tid, 0, 23)
    await ENGINE.handle_request(tid, -999001, 503, "#заявка Отменяемая", notify=_notify)
    async with get_session() as s:
        q2 = await repo.pending_delayed(s, tid)
        check("заявка в очереди", len(q2) == 1)
        okc = await repo.cancel_delayed(s, q2[0].id, tenant_id=tid)
    check("отмена сработала", okc is True)
    async with get_session() as s:
        check("из очереди убрана", await repo.pending_delayed(s, tid) == [])
    w.sent.clear()
    n3 = await ENGINE.flush_delayed_requests()
    check("отменённая утром не уходит", n3 == 0)

    print("\n── 6. Чужую заявку отменить нельзя ──")
    async with get_session() as s:
        other = await repo.create_tenant(s, owner_tg_id=901, company_name="Соседи")
        await repo.set_quiet_hours(s, tid, 0, 23)
    await ENGINE.handle_request(tid, -999001, 504, "#заявка Чужая", notify=_notify)
    async with get_session() as s:
        mine = (await repo.pending_delayed(s, tid))[0]
        bad = await repo.cancel_delayed(s, mine.id, tenant_id=other.id)
    check("отмена от чужой конторы отбита", bad is False)
    async with get_session() as s:
        check("заявка осталась в очереди", len(await repo.pending_delayed(s, tid)) == 1)

    ENGINE._tg_workers.pop(aid, None)
    ENGINE._acc_tenant.pop(aid, None)
    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


async def _empty_queue(tid) -> bool:
    async with get_session() as s:
        return await repo.pending_delayed(s, tid) == []


if __name__ == "__main__":
    asyncio.run(main())
