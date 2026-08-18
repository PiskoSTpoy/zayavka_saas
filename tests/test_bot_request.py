# -*- coding: utf-8 -*-
"""ГЛАВНЫЙ СЦЕНАРИЙ ПРОДУКТА: заявку пишут ПРЯМО БОТУ в личку.

Никаких групп-источников: менеджер написал боту «#заявка ...» → рассылка ушла
СТРОГО по ЕГО аккаунтам и ЕГО чатам, отчёт вернулся ему же в бот.

Запуск: .venv/Scripts/python.exe tests/test_bot_request.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_botreq.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_botreq")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_p = ROOT / "data" / "test_botreq.db"
if _p.exists():
    _p.unlink()

from app.db import init_db, get_session
from app import repo, config
from app.models import Platform, AccountStatus

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class FakeWorker:
    def __init__(self):
        self.started = self._started = True
        self.sent = []
    async def broadcast(self, text, group_ids, delay=(0, 0)):
        self.sent += list(group_ids)
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids)}
    async def list_groups(self):
        return []
    async def stop(self):
        self.started = self._started = False


# ── Отдельный блок: ОДИН НОМЕР — ОДНА КОНТОРА (корень «войны сессий» WhatsApp) ──
async def test_phone_guard():
    from app.db import get_session as _gs
    from app.models import Platform as P, AccountStatus as S
    async with _gs() as s:
        t1 = await repo.create_tenant(s, owner_tg_id=501, company_name="Контора А")
        t2 = await repo.create_tenant(s, owner_tg_id=502, company_name="Контора Б")
        a = await repo.add_account(s, t1.id, P.whatsapp, "+79990001122", manager_tg_id=501)
        await repo.set_account_status(s, a.id, S.active)
        check("номер подключён в конторе А", a.id is not None)
        # тот же номер во ВТОРОЙ конторе — запрещено
        try:
            await repo.add_account(s, t2.id, P.whatsapp, "+79990001122", manager_tg_id=502)
            check("тот же номер во второй конторе отклонён", False)
        except repo.PhoneBusy:
            check("тот же номер во второй конторе отклонён", True)
        # переподключение в СВОЕЙ конторе по-прежнему работает
        again = await repo.add_account(s, t1.id, P.whatsapp, "+79990001122", manager_tg_id=501)
        check("переподключение в своей конторе разрешено", again.id == a.id)
        # другой платформы тот же номер — можно (это другое устройство)
        other = await repo.add_account(s, t2.id, P.telegram, "+79990001122", manager_tg_id=502)
        check("на другой платформе номер не блокируется", other.id is not None)
        # номер со сломанным статусом не запирает навсегда
        b = await repo.add_account(s, t1.id, P.whatsapp, "+79990003344", manager_tg_id=501)
        await repo.set_account_status(s, b.id, S.banned)
        moved = await repo.add_account(s, t2.id, P.whatsapp, "+79990003344", manager_tg_id=502)
        check("забаненный номер можно перенести в другую контору", moved.id is not None)


async def main():
    await init_db()
    from app.engine.manager import ENGINE
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=100, company_name="СпецТех")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_send_target(s, tid, 0)      # без лимита — считаем охват честно
        # Владелец (tg=100) и менеджер Илья (tg=200), у каждого свой аккаунт и чаты
        accO = await repo.add_account(s, tid, Platform.telegram, "+70000000001",
                                      manager_tg_id=100)
        accI = await repo.add_account(s, tid, Platform.telegram, "+70000000002",
                                      manager_tg_id=200)
        await repo.set_account_status(s, accO.id, AccountStatus.active)
        await repo.set_account_status(s, accI.id, AccountStatus.active)
        O, I = accO.id, accI.id
        for i in range(2):
            await repo.add_group(s, tid, Platform.telegram, f"-O{i}", f"чат владельца {i}", account_id=O)
        for i in range(3):
            await repo.add_group(s, tid, Platform.telegram, f"-I{i}", f"чат Ильи {i}", account_id=I)

    fwO, fwI = FakeWorker(), FakeWorker()
    ENGINE._tg_workers[O] = fwO; ENGINE._acc_tenant[O] = tid
    ENGINE._tg_workers[I] = fwI; ENGINE._acc_tenant[I] = tid

    said: list[str] = []
    async def notify(text):
        said.append(text)

    async def send(uid, text, mid, fresh=True):
        """fresh=False — НЕ сбрасывать дедуп (нужно, чтобы проверить его срабатывание)."""
        fwO.sent.clear(); fwI.sent.clear(); said.clear()
        if fresh:
            ENGINE._recent_msgs.clear(); ENGINE._req_chats.clear(); ENGINE._cursors.clear()
        ENGINE._last_dispatch = None
        res = await ENGINE.handle_request(
            tid, chat_id=f"bot:{uid}", message_id=str(mid), text=text,
            manager_tg_id=uid, notify=notify)
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        return res, set(fwO.sent), set(fwI.sent)

    # ── ГЛАВНОЕ: заявка Ильи уходит ТОЛЬКО в чаты Ильи ──
    res, o, i = await send(200, "#заявка нужен экскаватор завтра Одинцово 89261112233", 1)
    check("заявка принята", res and res["ok"])
    check("ушла в чаты автора (Илья, 3 чата)", i == {"-I0", "-I1", "-I2"})
    check("НЕ ушла в чужие чаты (владельца)", o == set())
    check("итог посчитан верно", res["planned"] == 3)
    check("канал в итоге назван", res["counts"].get("Telegram") == 3)
    check("автору пришёл отчёт о доставке", any("Доставлено" in x for x in said))

    # ── Заявка владельца → только его чаты ──
    res, o, i = await send(100, "#заявка самосвал на послезавтра 89261112244", 2)
    check("заявка владельца ушла в его 2 чата", o == {"-O0", "-O1"} and i == set())

    # ── Без тега — не заявка, человеку объясняют ──
    res, o, i = await send(200, "привет, ты тут?", 3)
    check("без тега не рассылаем", o == set() and i == set() and not res["ok"])
    check("причина: нет тега", res["reason"] == "no_tag")
    check("человеку показали пример", any("#заявка" in x for x in said))

    # ── Тег без текста ──
    res, o, i = await send(200, "#заявка", 4)
    check("тег без текста не рассылаем", not res["ok"] and res["reason"] == "empty_text")
    check("объяснили, что текста нет", any("текста заявки нет" in x for x in said))

    # ── Дубль в течение минуты ──
    res1, _, i1 = await send(200, "#заявка нужен трал 20 тонн 89261119999", 5)
    check("первая заявка ушла", res1["ok"] and i1)
    res, o, i = await send(200, "#заявка нужен трал 20 тонн 89261119999", 5, fresh=False)
    check("двойная доставка не рассылается", not res["ok"] and res["reason"] == "duplicate")
    check("повторно ничего не отправлено", o == set() and i == set())
    check("автору объяснили про повтор", any("уже ушла" in x for x in said))

    # ── Менеджер без подключённого аккаунта ──
    res, o, i = await send(999, "#заявка автовышка 22 метра 89261110000", 6)
    check("без аккаунта не рассылаем", not res["ok"] and res["reason"] == "no_accounts")
    check("сказали подключить мессенджер", any("Подключить аккаунт" in x for x in said))

    # ── Аккаунт есть, но воркер офлайн ──
    ENGINE._tg_workers.pop(I, None)
    res, o, i = await send(200, "#заявка ямобур на пятницу 89261112255", 7)
    check("офлайн — не рассылаем", not res["ok"] and res["reason"] == "offline")
    check("сказали переподключить", any("не в сети" in x for x in said))
    ENGINE._tg_workers[I] = fwI

    # ── Подписка кончилась ──
    async with get_session() as s:
        await repo.expire_subscription(s, tid) if hasattr(repo, "expire_subscription") else None
    if hasattr(repo, "expire_subscription"):
        res, o, i = await send(200, "#заявка каток на завтра 89261112266", 8)
        check("без подписки не рассылаем", not res["ok"] and res["reason"] == "no_subscription")
        check("сказали продлить", any("Подписка неактивна" in x for x in said))
        async with get_session() as s:
            await repo.activate_subscription(s, tid, days=30)

    # ── ЛИМИТ КОМАНДЫ: 5 человек по тарифу ──
    async with get_session() as s:
        check("лимит по умолчанию 5", config.TEAM_LIMIT == 5)
        # владелец уже в команде (create_tenant добавляет его)
        left0 = await repo.team_seats_left(s, tid)
        added = 0
        for n in range(10):
            try:
                if await repo.add_member(s, tid, 1000 + n, display_name=f"Сотрудник {n}"):
                    added += 1
            except repo.TeamFull:
                break
        members = await repo.list_members(s, tid)
        check(f"в команде ровно {config.TEAM_LIMIT} человек", len(members) == config.TEAM_LIMIT)
        check("свободных мест не осталось", await repo.team_seats_left(s, tid) == 0)
        check("добавили ровно столько, сколько было мест", added == left0)
        # повторный вход уже добавленного не отнимает место и не падает
        again = await repo.add_member(s, tid, 1000, display_name="Сотрудник 0")
        check("повторный вход участника не занимает место", again is False)
        # лишний — получает отказ
        try:
            await repo.add_member(s, tid, 7777, display_name="Лишний")
            check("шестой человек отклонён", False)
        except repo.TeamFull:
            check("шестой человек отклонён", True)
        # освободили место — снова можно
        await repo.remove_member(s, tid, 1000)
        check("после удаления место освободилось", await repo.team_seats_left(s, tid) == 1)
        check("на освободившееся место заходит новый",
              await repo.add_member(s, tid, 7777, display_name="Новый") is True)

    await test_phone_guard()

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
