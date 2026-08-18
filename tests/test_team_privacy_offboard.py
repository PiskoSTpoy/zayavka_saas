# -*- coding: utf-8 -*-
"""ПРИВАТНОСТЬ «СТАТУСА» И УВОЛЬНЕНИЕ СОТРУДНИКА.

Две находки инвентаризации 10.08:

1. «📊 Статус» печатал телефоны ВСЕЙ конторы любому члену команды. Человек,
   приглашённый по ссылке, видел рабочие номера коллег — ему это не нужно (он
   рассылает со своих), а номера уходят вместе с ним, когда он уходит.

2. УДАЛЕНИЕ ИЗ КОМАНДЫ удаляло только строку членства. Подключённые номера
   ушедшего продолжали рассылать заявки за контору: человек уволился, а его
   личный WhatsApp месяцами работал на бывшего работодателя. И самого человека
   никто не уведомлял — для него бот просто «сломался».

Запуск: .venv/Scripts/python.exe tests/test_team_privacy_offboard.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_offboard.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_offboard")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_offboard.db"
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

OWNER, EMP = 9600, 9601
OWNER_PHONE, EMP_PHONE = "+70000009611", "+70000009622"


class FakeUser:
    def __init__(s, uid): s.id = uid; s.first_name = "Т"; s.last_name = ""
class FakeMsg:
    def __init__(s, uid): s.from_user = FakeUser(uid); s.answers = []
    async def answer(s, t, reply_markup=None, **k): s.answers.append((t, reply_markup)); return s
class FakeBot:
    def __init__(s): s.dms = []
    async def send_message(s, chat_id, text, **k): s.dms.append((chat_id, text))
    async def get_me(s): return type("M", (), {"username": "test_bot"})()
class FakeCB:
    def __init__(s, uid, data=""):
        s.from_user = FakeUser(uid); s.data = data; s.message = FakeMsg(uid)
        s.alerts = []; s.bot = FakeBot()
    async def answer(s, t="", show_alert=False):
        if t: s.alerts.append(t)


class W:
    def __init__(self):
        self.started = self._started = True
        self.stopped = False
    async def list_groups(self): return []
    async def stop(self): self.stopped = True; self.started = self._started = False


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=OWNER, company_name="УвольнениеТест")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.add_member(s, tid, EMP, "Игорь Менеджер")
        a_own = await repo.add_account(s, tid, Platform.telegram, OWNER_PHONE,
                                       manager_tg_id=OWNER)
        a_emp = await repo.add_account(s, tid, Platform.telegram, EMP_PHONE,
                                       manager_tg_id=EMP)
        for a in (a_own, a_emp):
            await repo.set_account_status(s, a.id, AccountStatus.active)
        own_id, emp_id = a_own.id, a_emp.id

    w_own, w_emp = W(), W()
    ENGINE._tg_workers[own_id] = w_own
    ENGINE._tg_workers[emp_id] = w_emp
    ENGINE._acc_tenant[own_id] = tid
    ENGINE._acc_tenant[emp_id] = tid

    print("── 1. Владелец видит все номера ──")
    cb_own = FakeCB(OWNER, "status")
    await CB.status(cb_own, tid, is_owner=True)
    txt_own = " ".join(a for a, _ in cb_own.message.answers)
    check("владелец видит свой номер", OWNER_PHONE in txt_own)
    check("владелец видит номер сотрудника", EMP_PHONE in txt_own)

    print("\n── 2. Сотрудник видит ТОЛЬКО свой ──")
    cb_emp = FakeCB(EMP, "status")
    await CB.status(cb_emp, tid, is_owner=False)
    txt_emp = " ".join(a for a, _ in cb_emp.message.answers)
    check("сотрудник видит свой номер", EMP_PHONE in txt_emp)
    check("чужой номер сотруднику НЕ показан", OWNER_PHONE not in txt_emp)
    check("сотруднику объяснили, что номера коллег скрыты",
          "коллег" in txt_emp)

    print("\n── 3. Увольнение: номера ушедшего перестают рассылать ──")
    cb_rm = FakeCB(OWNER, f"team_rm:{EMP}")
    await CB.team_remove(cb_rm, tid, is_owner=True)

    async with get_session() as s:
        members = await repo.list_members(s, tid)
        accs = {a.id: a for a in await repo.list_accounts(s, tid)}
    check("сотрудник убран из команды",
          all(m.tg_id != EMP for m in members))
    check("его канал реально остановлен", w_emp.stopped is True)
    check("его аккаунт снят с активных", accs[emp_id].status != AccountStatus.active)
    check("движок больше не считает его аккаунт своим",
          emp_id not in ENGINE._tg_workers)

    print("\n── 4. Аккаунты владельца не пострадали ──")
    check("канал владельца работает", w_own.stopped is False)
    check("его аккаунт остался активным", accs[own_id].status == AccountStatus.active)

    print("\n── 5. Человека уведомили, владельцу отчитались ──")
    dms = [txt for uid, txt in cb_rm.bot.dms if uid == EMP]
    check("ушедшему пришло сообщение", len(dms) == 1)
    check("в нём сказано, что доступ закрыт", dms and "доступ" in dms[0].lower())
    check("и что аккаунты остались его",
          dms and "остались вашими" in dms[0])
    owner_txt = " ".join(a for a, _ in cb_rm.message.answers)
    check("владельцу показали, сколько номеров отключено",
          "отключено от рассылки" in owner_txt)

    print("\n── 6. Сотрудник уволить никого не может ──")
    async with get_session() as s:
        await repo.add_member(s, tid, 9602, "Второй")
        await repo.add_member(s, tid, 9603, "Третий")
        before = len(await repo.list_members(s, tid))
    cb_bad = FakeCB(9602, "team_rm:9603")     # сотрудник пытается убрать коллегу
    await CB.team_remove(cb_bad, tid, is_owner=False)
    async with get_session() as s:
        after = await repo.list_members(s, tid)
    check("никого не убрал", len(after) == before
          and any(m.tg_id == 9603 for m in after))
    check("сотрудник получил отказ",
          any("владелец" in (a or "").lower() for a in cb_bad.alerts))

    for i in (own_id, emp_id):
        ENGINE._tg_workers.pop(i, None)
        ENGINE._acc_tenant.pop(i, None)
    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
