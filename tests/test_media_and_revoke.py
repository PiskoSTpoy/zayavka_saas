# -*- coding: utf-8 -*-
"""ЗАЯВКА ФОТОГРАФИЕЙ И ОТЗЫВ ССЫЛКИ-ПРИГЛАШЕНИЯ.

Две находки инвентаризации 10.08:

1. ФОТО С ПОДПИСЬЮ НЕ ОБРАБАТЫВАЛОСЬ ВООБЩЕ. Мастер заявки ждал строго текст
   (`F.text`), и сообщение с картинкой не ловил ни один обработчик: бот молчал,
   человек считал его сломанным, заявка не уходила. А в поле это обычный способ —
   прораб фоткает объект и пишет заявку в подписи.

2. ССЫЛКУ-ПРИГЛАШЕНИЕ НЕЛЬЗЯ БЫЛО ОТОЗВАТЬ. Она постоянная и многоразовая, её
   пересылают в рабочие чаты и она утекает. Функция отзыва в repo была написана
   с самого начала, но не вызывалась НИОТКУДА, кроме тестов: экран честно писал
   «действующих ссылок N» и не давал их закрыть.

Запуск: .venv/Scripts/python.exe tests/test_media_and_revoke.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_media.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_media")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_media.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus
from app.engine.manager import ENGINE
from app.tenant import client_bot as CB

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")

OWNER = 9500


class FakeState:
    def __init__(s): s.st = None; s.data = {}
    async def clear(s): s.st = None
    async def set_state(s, v): s.st = v
    async def get_state(s): return s.st
    async def update_data(s, **kw): s.data.update(kw)
    async def get_data(s): return dict(s.data)


class FakeUser:
    def __init__(s, uid=OWNER): s.id = uid; s.first_name = "В"; s.last_name = ""


class FakeMsg:
    def __init__(s, caption=None, text=None, mid=1):
        s.from_user = FakeUser(); s.caption = caption; s.text = text
        s.message_id = mid; s.answers = []
        s.chat = type("C", (), {"id": OWNER})()
    async def answer(s, t, reply_markup=None, **k):
        s.answers.append((t, reply_markup)); return s
    async def delete(s): pass


class FakeCB:
    def __init__(s, data=""):
        s.from_user = FakeUser(); s.data = data; s.message = FakeMsg(); s.alerts = []
    async def answer(s, t="", show_alert=False):
        if t: s.alerts.append(t)


class W:
    def __init__(self):
        self.started = self._started = True
        self.sent = []
    async def broadcast(self, text, group_ids, delay=(0, 0)):
        self.sent.append(text)
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids), "failed": []}
    async def list_groups(self): return []
    async def stop(self): pass


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=OWNER, company_name="МедиаТест")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000009501",
                                     manager_tg_id=OWNER)
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        cat = await repo.add_category(s, tid, "Автокран", ["автокран", "кран"])
        for i in range(4):
            await repo.add_group(s, tid, Platform.telegram, f"g{i}", f"Краны {i}",
                                 account_id=aid, category_id=cat.id)
    w = W()
    ENGINE._tg_workers[aid] = w
    ENGINE._acc_tenant[aid] = tid

    print("── 1. Фото с заявкой в подписи (в мастере) ──")
    st = FakeState(); await st.set_state(CB.ReqFSM.text)
    m = FakeMsg(caption="Автокран 25 тонн, Одинцово, завтра 8:00, +79001112233", mid=11)
    await CB.newreq_got_media(m, st, tid)
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    # Заявка идёт в ПРЕДПРОСМОТР (так работает весь продукт), а не сразу в чаты.
    preview = " ".join(a for a, _ in m.answers)
    check("по фото с подписью показан предпросмотр заявки",
          "Готово к рассылке" in preview or "Разослать" in preview)
    check("предпросмотр посчитал чаты (значит текст подписи разобран как заявка)",
          any("чат" in a.lower() for a, _ in m.answers))
    check("человеку сказали, что файл не пересылается",
          any("файл" in a.lower() for a, _ in m.answers))

    print("\n── 2. Фото БЕЗ внятной подписи — понятная подсказка, не молчание ──")
    st2 = FakeState(); await st2.set_state(CB.ReqFSM.text)
    m2 = FakeMsg(caption="кран", mid=12)
    before = len(w.sent)
    await CB.newreq_got_media(m2, st2, tid)
    check("рассылки нет", len(w.sent) == before)
    check("объяснили, что нужен текст с деталями",
          m2.answers and "текст" in m2.answers[-1][0].lower())

    print("\n── 3. Фото ВНЕ мастера: с тегом — рассылаем, без тега — подсказка ──")
    m3 = FakeMsg(caption="#заявка Автокран 40 тонн, Химки, послезавтра, +79005556677", mid=13)
    before = len(w.sent)
    await CB.any_media_request(m3, FakeState(), tid)
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    prev3 = " ".join(a for a, _ in m3.answers)
    check("фото с тегом в подписи дошло до предпросмотра",
          "Разослать" in prev3 or "Готово к рассылке" in prev3)

    m4 = FakeMsg(caption="красивый кран", mid=14)
    before = len(w.sent)
    await CB.any_media_request(m4, FakeState(), tid)
    check("фото без тега не рассылается", len(w.sent) == before)
    check("бот не молчит, а подсказывает",
          m4.answers and "Разослать заявку" in m4.answers[-1][0])

    busy = FakeState(); await busy.set_state(CB.Connect.code)
    m5 = FakeMsg(caption="#заявка не должно уйти сейчас", mid=15)
    before = len(w.sent)
    await CB.any_media_request(m5, busy, tid)
    check("во время другого диалога (ввод кода) фото не перехватываем",
          len(w.sent) == before and not m5.answers)

    print("\n── 4. Отзыв ссылки-приглашения ──")
    async with get_session() as s:
        token = await repo.get_or_create_team_invite(s, tid, OWNER)
        open_before = len(await repo.list_open_invites(s, tid))
    check("ссылка выдана и числится действующей", open_before == 1)

    cb = FakeCB("team_revoke")
    await CB.team_revoke(cb, tid, is_owner=True)
    async with get_session() as s:
        open_after = len(await repo.list_open_invites(s, tid))
        used = await repo.consume_team_invite(s, token, 777001)
    check("после отзыва действующих ссылок нет", open_after == 0)
    check("по отозванной ссылке в кабинет не войти", not used)
    check("владельцу сказали, что ссылки закрыты",
          any("закрыт" in a.lower() for a, _ in cb.message.answers))

    print("\n── 5. Отзыв — только владельцу ──")
    async with get_session() as s:
        await repo.get_or_create_team_invite(s, tid, OWNER)
    cb2 = FakeCB("team_revoke")
    await CB.team_revoke(cb2, tid, is_owner=False)
    async with get_session() as s:
        still = len(await repo.list_open_invites(s, tid))
    check("сотрудник ссылки не отзывает", still == 1)
    check("и получает внятный отказ",
          any("владелец" in (a or "").lower() for a in cb2.alerts))

    ENGINE._tg_workers.pop(aid, None)
    ENGINE._acc_tenant.pop(aid, None)
    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
