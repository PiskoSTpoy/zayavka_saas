# -*- coding: utf-8 -*-
"""ОТКЛИКИ НА ЗАЯВКИ: сервис показывает не работу, а результат.

Замысел (план роста, ночь на 12.08). Сегодня владелец видит «разослано 817
сообщений» и не знает главного — ответил ли хоть кто-нибудь. Это разница между
«мы поработали» и «мы привели вам заказ», и платят именно за второе.

Как ловим: WhatsApp-воркер и так видит все сообщения групп. Ответ на заявку —
это quoted-сообщение, id оригинала лежит в contextInfo.stanzaId. Воркер копит
такие события, движок сопоставляет их с тем, что мы рассылали.

Границы:
  • отслеживание выключено по умолчанию — лишних строк в БД не появляется;
  • чужая переписка в чате откликом НЕ считается, только ответ на наше сообщение;
  • один ответ не может посчитаться дважды при повторном опросе воркера;
  • старые записи об отправленных сообщениях убираются, иначе таблица растёт
    на ~800 строк в сутки на клиента.

Запуск: .venv/Scripts/python.exe tests/test_replies.py"""
import asyncio
import datetime as dt
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_replies.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_replies")
os.environ["ADMIN_TG_IDS"] = ""
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_replies.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus, SentMessage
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


class WaWorker:
    """Воркер WhatsApp: рассылает и отдаёт накопленные ответы (как настоящий)."""
    def __init__(self):
        self.started = self._started = True
        self.queued = []          # что отдаст следующий fetch_replies
        self.sent = []

    async def list_groups(self): return []
    async def broadcast(self, text, gids, delay=(0, 0)):
        refs = [{"group_id": str(g), "ref": f"WAMSG{i}"} for i, g in enumerate(gids)]
        self.sent.append((text, list(gids)))
        return {"ok": len(gids), "error": 0, "failed": [], "total": len(gids),
                "sent_refs": refs}
    async def fetch_replies(self):
        out, self.queued = self.queued, []
        return out
    async def stop(self): self.started = self._started = False


async def main():
    await init_db()

    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=950, company_name="Отклики")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_client_bot(s, tid, "1:AAA", "reply_bot")
        acc = await repo.add_account(s, tid, Platform.whatsapp, "+70000009501")
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        for i in range(2):
            await repo.add_group(s, tid, Platform.whatsapp, f"12036{i}@g.us",
                                 f"АРЕНДА СПЕЦТЕХНИКИ {i}", account_id=aid)
        await repo.set_source(s, tid, Platform.whatsapp, "src@g.us", "Источник")

    w = WaWorker()
    ENGINE._wa_workers = {aid: w}
    ENGINE._acc_tenant[aid] = tid

    print("── 1. Выключено по умолчанию — ничего не пишем и не опрашиваем ──")
    async with get_session() as s:
        check("отслеживание выключено", await repo.get_track_replies(s) is False)
    await ENGINE.handle_request(tid, "src@g.us", 601, "#заявка Кран 25 тонн")
    for _ in range(60):
        if w.sent: break
        await asyncio.sleep(0.05)
    check("заявка разослана", len(w.sent) >= 1)
    async with get_session() as s:
        from sqlalchemy import select
        rows = (await s.execute(select(SentMessage))).scalars().all()
    check("отправленные сообщения НЕ сохранялись", rows == [])
    w.queued = [{"chat_id": "120360@g.us", "reply_ref": "R1", "quoted_ref": "WAMSG0",
                 "author": "Иван", "author_id": "79001@lid", "text": "Свободен, беру"}]
    check("опрос ответов ничего не делает", await ENGINE.collect_replies() == 0)

    print("\n── 2. Включили: ответ на нашу заявку становится откликом ──")
    async with get_session() as s:
        await repo.set_track_replies(s, True)
    w.sent.clear()
    await ENGINE.handle_request(tid, "src@g.us", 602, "#заявка Экскаватор на завтра")
    for _ in range(60):
        if w.sent: break
        await asyncio.sleep(0.05)
    async with get_session() as s:
        from sqlalchemy import select
        rows = (await s.execute(select(SentMessage))).scalars().all()
    check("отправленные сообщения запомнены", len(rows) >= 1)
    check("привязаны к заявке", any(r.request_msg_id == "602" for r in rows))

    w.queued = [{"chat_id": rows[0].chat_id, "reply_ref": "R100",
                 "quoted_ref": rows[0].msg_ref, "author": "Пётр",
                 "author_id": "79002@lid", "text": "Есть свободный, звоните"}]
    n = await ENGINE.collect_replies()
    check("отклик пойман", n == 1)
    async with get_session() as s:
        rep = await repo.new_replies(s, tid)
    check("отклик записан", len(rep) == 1)
    check("видно, кто ответил", rep and rep[0].author == "Пётр")
    check("виден текст ответа", rep and "звоните" in rep[0].text)
    check("видно, на какую заявку", rep and rep[0].request_msg_id == "602")
    check("видно название чата", rep and "АРЕНДА" in (rep[0].chat_title or ""))

    print("\n── 3. Чужая переписка откликом не считается ──")
    w.queued = [{"chat_id": rows[0].chat_id, "reply_ref": "R101",
                 "quoted_ref": "ЧУЖОЕ_СООБЩЕНИЕ", "author": "Кто-то",
                 "author_id": "79003@lid", "text": "а вы кран продаёте?"}]
    n2 = await ENGINE.collect_replies()
    check("ответ на чужое сообщение пропущен", n2 == 0)
    async with get_session() as s:
        check("в откликах по-прежнему один", len(await repo.new_replies(s, tid)) == 1)

    print("\n── 4. Один ответ не считается дважды ──")
    w.queued = [{"chat_id": rows[0].chat_id, "reply_ref": "R100",
                 "quoted_ref": rows[0].msg_ref, "author": "Пётр",
                 "author_id": "79002@lid", "text": "Есть свободный, звоните"}]
    n3 = await ENGINE.collect_replies()
    check("повторная выдача воркера не задвоила отклик", n3 == 0)
    async with get_session() as s:
        check("отклик всё ещё один", len(await repo.new_replies(s, tid)) == 1)

    print("\n── 5. Счётчик на самом сообщении ──")
    async with get_session() as s:
        src = await s.get(SentMessage, rows[0].id)
    check("у сообщения отмечен 1 ответ", src.replies == 1)

    print("\n── 6. Пометка «показано владельцу» ──")
    async with get_session() as s:
        ids = [r.id for r in await repo.new_replies(s, tid)]
        await repo.mark_replies_notified(s, ids)
    async with get_session() as s:
        check("после показа новых откликов нет", await repo.new_replies(s, tid) == [])

    print("\n── 7. Уборка старых записей ──")
    async with get_session() as s:
        old = SentMessage(tenant_id=tid, platform=Platform.whatsapp,
                          chat_id="120360@g.us", msg_ref="СТАРОЕ",
                          sent_at=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=10))
        s.add(old)
    async with get_session() as s:
        killed = await repo.purge_old_sent(s, days=3)
    check("старая запись убрана", killed >= 1)
    async with get_session() as s:
        from sqlalchemy import select
        left = (await s.execute(select(SentMessage))).scalars().all()
    check("свежие записи не тронуты", all(r.msg_ref != "СТАРОЕ" for r in left) and left)


    print("\n── 8. Telegram: ответ ловится напрямую, без опроса ──")
    # У Telegram нет очереди в воркере: Telethon живёт в этом же процессе и
    # отдаёт событие сразу, поэтому проверяем сам хук.
    async with get_session() as s:
        await repo.add_group(s, tid, Platform.telegram, "-100777", "ТГ ЗАЯВКИ",
                             account_id=aid)
        await repo.remember_sent(s, tid, Platform.telegram,
                                 [{"group_id": "-100777", "ref": "555"}],
                                 request_msg_id="700")
    hook = ENGINE._reply_hook(tid)
    await hook({"chat_id": "-100777", "reply_ref": "556", "quoted_ref": "555",
                "author": "Андрей", "author_id": "42", "text": "Возьму, когда нужно?"})
    async with get_session() as s:
        tg_reps = [r for r in await repo.new_replies(s, tid)
                   if r.platform == Platform.telegram]
    check("отклик из Telegram записан", len(tg_reps) == 1)
    check("видно автора", tg_reps and tg_reps[0].author == "Андрей")
    check("привязан к нужной заявке", tg_reps and tg_reps[0].request_msg_id == "700")

    await hook({"chat_id": "-100777", "reply_ref": "557", "quoted_ref": "ЧУЖОЕ",
                "author": "Кто-то", "author_id": "43", "text": "не по теме"})
    async with get_session() as s:
        tg_reps2 = [r for r in await repo.new_replies(s, tid)
                    if r.platform == Platform.telegram]
    check("ответ на чужое сообщение в Telegram пропущен", len(tg_reps2) == 1)

    ENGINE._wa_workers.pop(aid, None)
    ENGINE._acc_tenant.pop(aid, None)
    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
