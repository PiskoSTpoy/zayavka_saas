# -*- coding: utf-8 -*-
"""ВСЁ ВКЛЮЧЕНО ОДНОВРЕМЕННО — проверка перед тем, как владелец нажмёт кнопки.

За ночь на 12.08 подготовлено семь вещей, и каждая проверена по отдельности. Но
включать их будут ВМЕСТЕ, а взаимодействие — как раз то место, где обычно и
ломается: подпись меняет текст, который потом ищет дедуп; тихие часы задерживают
заявку, для которой уже записаны отправленные сообщения; отклики читают то, что
записала рассылка с подписью.

Проверяем сквозной день с включённым всем:
  1. заявка уходит с подписью и попадает в отчёт;
  2. отправленные сообщения запомнены — на них можно поймать отклик;
  3. отклик ловится и попадает в вечернюю сводку;
  4. ночная заявка уходит в очередь, а не в чаты;
  5. включение одной фичи не ломает соседние.

Запуск: .venv/Scripts/python.exe tests/test_all_features_on.py"""
import asyncio
import datetime as dt
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_allon.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_allon")
os.environ["ADMIN_TG_IDS"] = ""
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_allon.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus, SentMessage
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


owner_msgs = []


class FakeRunner:
    async def send_to_tenant_owner(self, tenant_id, text):
        owner_msgs.append(text)
        return True


class Worker:
    def __init__(self):
        self.started = self._started = True
        self.sent = []
        self.queued = []

    async def list_groups(self): return []
    async def broadcast(self, text, gids, delay=(0, 0)):
        self.sent.append((text, list(gids)))
        return {"ok": len(gids), "error": 0, "failed": [], "total": len(gids),
                "sent_refs": [{"group_id": str(g), "ref": f"M{i}"}
                              for i, g in enumerate(gids)]}
    async def fetch_replies(self):
        out, self.queued = self.queued, []
        return out
    async def stop(self): self.started = self._started = False


async def wait_sent(w, n=1, timeout=8.0):
    end = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < end:
        if len(w.sent) >= n:
            return True
        await asyncio.sleep(0.05)
    return False


async def main():
    await init_db()
    RUNNER_MOD.RUNNER = FakeRunner()
    RUNNER_MOD.MAIN_BOT_USERNAME = "rosilkabotglavniy_bot"

    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=990, company_name="Всё включено")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_client_bot(s, tid, "1:AAA", "allon_bot")
        acc = await repo.add_account(s, tid, Platform.whatsapp, "+70000009901")
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        for i in range(3):
            await repo.add_group(s, tid, Platform.whatsapp, f"1203{i}@g.us",
                                 f"ЗАЯВКИ СПЕЦТЕХНИКА {i}", account_id=aid)
        await repo.set_source(s, tid, Platform.whatsapp, "src@g.us", "Источник")

        # ВКЛЮЧАЕМ ВСЁ СРАЗУ — как это сделает владелец кнопками
        await repo.set_promo_enabled(s, True)
        await repo.set_track_replies(s, True)
        await repo.set_second_touch_days(s, 5)
        await repo.set_referral_nudge_days(s, 7)
        await repo.set_setting(s, "watch_channels", "1")

    w = Worker()
    ENGINE._wa_workers = {aid: w}
    ENGINE._acc_tenant[aid] = tid

    print("── 1. Дневная заявка: подпись + запоминание отправленного ──")
    await ENGINE.handle_request(tid, "src@g.us", 801, "#заявка Кран 25 тонн, Химки")
    check("заявка ушла", await wait_sent(w))
    text_sent = w.sent[0][0] if w.sent else ""
    check("текст заявки на месте", "Кран 25 тонн" in text_sent)
    check("подпись добавлена", "Рассылка заявок" in text_sent or "@" in text_sent)
    async with get_session() as s:
        from sqlalchemy import select
        rows = (await s.execute(select(SentMessage))).scalars().all()
    check("отправленные сообщения запомнены", len(rows) == 3)
    check("привязаны к заявке", all(r.request_msg_id == "801" for r in rows))

    print("\n── 2. Отклик ловится на сообщении С ПОДПИСЬЮ ──")
    # Важно: подпись изменила текст, но сопоставление идёт по id сообщения,
    # а не по тексту — проверяем, что это так и есть.
    w.queued = [{"chat_id": rows[0].chat_id, "reply_ref": "R1",
                 "quoted_ref": rows[0].msg_ref, "author": "Иван",
                 "author_id": "79001@lid", "text": "Свободен, беру"}]
    check("отклик пойман", await ENGINE.collect_replies() == 1)
    async with get_session() as s:
        reps = await repo.new_replies(s, tid)
    check("отклик записан", len(reps) == 1)

    print("\n── 3. Отклик попадает в вечернюю сводку ──")
    owner_msgs.clear()
    await ENGINE._daily_manager_digest()
    digest = "\n".join(owner_msgs)
    check("сводка ушла владельцу", bool(digest))
    check("в ней есть заявки", "Заявок" in digest)
    check("и разосланные сообщения", "Разослано сообщений" in digest)
    check("и ОТКЛИКИ", "Ответили на заявки" in digest)
    check("виден автор отклика", "Иван" in digest)
    async with get_session() as s:
        check("показанные отклики помечены", await repo.new_replies(s, tid) == [])

    print("\n── 4. Ночная заявка уходит в очередь, а не в чаты ──")
    async with get_session() as s:
        await repo.set_quiet_hours(s, tid, 0, 23)      # окно на все сутки
    w.sent.clear()
    res = await ENGINE.handle_request(tid, "src@g.us", 802, "#заявка Ночной трал")
    check("в чаты не ушло", w.sent == [])
    check("причина — тихие часы", res.get("reason") == "quiet_hours")
    async with get_session() as s:
        check("лежит в очереди", len(await repo.pending_delayed(s, tid)) == 1)
    async with get_session() as s:
        from sqlalchemy import select
        rows2 = (await s.execute(select(SentMessage))).scalars().all()
    check("для неё ничего не «отправлено» (нечего запоминать)", len(rows2) == 3)

    print("\n── 5. Утром отложенная уходит — и тоже с подписью ──")
    async with get_session() as s:
        q = (await repo.pending_delayed(s, tid))[0]
        from app.models import DelayedRequest
        row = await s.get(DelayedRequest, q.id)
        row.send_after = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
    async with get_session() as s:
        await repo.set_quiet_hours(s, tid, 0, 0)
    w.sent.clear()
    n = await ENGINE.flush_delayed_requests()
    check("отложенная разослана", n == 1 and await wait_sent(w))
    night_text = w.sent[0][0] if w.sent else ""
    check("текст сохранён", "Ночной трал" in night_text)
    check("подпись на месте и здесь", "@" in night_text)

    print("\n── 6. Освобождение от подписи работает при всём включённом ──")
    async with get_session() as s:
        await repo.set_promo_exempt(s, tid, True)
    w.sent.clear()
    await ENGINE.handle_request(tid, "src@g.us", 803, "#заявка Экскаватор без подписи")
    await wait_sent(w)
    clean = w.sent[0][0] if w.sent else ""
    check("подписи нет у освобождённого", "Рассылка заявок" not in clean)
    check("сама заявка не пострадала", "Экскаватор" in clean)

    print("\n── 7. Присмотр за каналами не мешает рассылке ──")
    told = await ENGINE.check_channels_alive()
    check("проверка каналов отработала без ошибок", isinstance(told, int))
    w.sent.clear()
    await ENGINE.handle_request(tid, "src@g.us", 804, "#заявка Самосвал 20 кубов")
    check("заявки по-прежнему уходят", await wait_sent(w))

    ENGINE._wa_workers.pop(aid, None)
    ENGINE._acc_tenant.pop(aid, None)
    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
