# -*- coding: utf-8 -*-
"""Просьба 04.08 (после провала с автосозданием отдельного бота через BotFather
в браузере): не плодить ботов на каждую контору — одна ПОСТОЯННАЯ ссылка на
команду в существующем кабинете. Заходить по ней может несколько разных
людей, выходить самому и возвращаться ТОЙ ЖЕ ссылкой.

Проверяем: get_or_create_team_invite не плодит второй токен на повторный клик
«Пригласить», ссылка переживает revoke→новый токен, сотрудник, вышедший из
команды, возвращается той же (уже использованной) ссылкой, кнопка «Выйти из
команды» показывается только сотруднику (не владельцу) и реально снимает
доступ, а владелец выйти из своей же команды не может.

Запуск: .venv/Scripts/python.exe tests/test_team_leave_rejoin.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_team_leave.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_team_leave")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_team_leave.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session
from app import repo

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class FakeState:
    def __init__(self): self.st = None; self.data = {}
    async def clear(self): self.st = None
    async def set_state(self, s): self.st = s
    async def get_state(self): return self.st
    async def update_data(self, **kw): self.data.update(kw)
    async def get_data(self): return dict(self.data)


class FakeUser:
    def __init__(self, uid): self.id = uid; self.first_name = "Тест"; self.last_name = ""


class FakeMsg:
    def __init__(self, uid, text="", mid=1):
        self.from_user = FakeUser(uid); self.text = text; self.message_id = mid
        self.answers = []
    async def answer(self, text, reply_markup=None, **kw):
        self.answers.append((text, reply_markup)); return FakeMsg(self.from_user.id)
    async def delete(self): pass


class FakeCB:
    def __init__(self, uid, data=""):
        self.from_user = FakeUser(uid); self.data = data; self.message = FakeMsg(uid)
        self.alerts = []
    async def answer(self, text="", show_alert=False):
        if text: self.alerts.append((text, show_alert))


class FakeBot:
    async def get_me(self):
        return type("Me", (), {"username": "test_reg_bot"})()


def buttons(markup):
    out = []
    for row in (getattr(markup, "inline_keyboard", None) or []):
        for b in row:
            out.append(b.text)
    return out


def button_data(markup, label_substr):
    for row in (getattr(markup, "inline_keyboard", None) or []):
        for b in row:
            if label_substr in (b.text or ""):
                return b.callback_data
    return None


async def main():
    await init_db()
    from app.tenant import client_bot as CB

    OWNER, EMP = 5001, 6002

    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=OWNER, company_name="ЛивТест")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.ensure_owner_member(s, tid, OWNER, display_name="Хозяин")

    # ============ 1) get_or_create не плодит второй токен на повторный клик ====
    cb1 = FakeCB(OWNER, "team_invite")
    cb1.bot = FakeBot()
    await CB.team_invite(cb1, tid, is_owner=True)
    link1 = cb1.message.answers[-1][0]
    cb2 = FakeCB(OWNER, "team_invite")
    cb2.bot = FakeBot()
    await CB.team_invite(cb2, tid, is_owner=True)
    link2 = cb2.message.answers[-1][0]
    check("повторный клик «Пригласить» отдаёт ТУ ЖЕ ссылку (не плодит вторую)",
          link1 == link2)
    check("текст явно говорит, что ссылка НЕ одноразовая",
          "не одноразов" in link1.lower())

    async with get_session() as s:
        invites = await repo.list_open_invites(s, tid)
    check("в базе ровно один действующий инвайт (не два)", len(invites) == 1)
    token = invites[0].token

    # ============ 2) сотрудник заходит по ссылке (как /start team_<token>) =====
    async with get_session() as s:
        got = await repo.consume_team_invite(s, token, EMP)
        check("ссылка ведёт в нужный кабинет", got == tid)
        await repo.add_member(s, tid, EMP, display_name="Сотрудник")
    async with get_session() as s:
        check("сотрудник в команде", await repo.is_team_member(s, tid, EMP))

    # ============ 3) главное меню: у сотрудника есть «Выйти», у владельца нет ==
    owner_menu = CB._main_menu(is_owner=True)
    emp_menu = CB._main_menu(is_owner=False)
    check("владелец НЕ видит «Выйти из команды»",
          not any("Выйти из команды" in b for b in buttons(owner_menu)))
    check("сотрудник ВИДИТ «Выйти из команды»",
          any("Выйти из команды" in b for b in buttons(emp_menu)))

    # ============ 4) владелец не может выйти из своей же команды ===============
    cb_owner_leave = FakeCB(OWNER, "team_leave")
    await CB.team_leave(cb_owner_leave, is_owner=True)
    check("владельцу отказано алертом", any(a[1] for a in cb_owner_leave.alerts))
    async with get_session() as s:
        check("владелец всё ещё в команде (не задели)",
              await repo.is_team_member(s, tid, OWNER))

    # ============ 5) сотрудник выходит: сначала подтверждение, потом сам выход =
    cb_leave = FakeCB(EMP, "team_leave")
    await CB.team_leave(cb_leave, is_owner=False)
    txt_confirm, kb_confirm = cb_leave.message.answers[-1]
    check("сначала спрашивают подтверждение, не выкидывают сразу", "Выйти" in txt_confirm)
    confirm_data = button_data(kb_confirm, "Да, выйти")
    check("есть кнопка подтверждения", bool(confirm_data))

    cb_confirm = FakeCB(EMP, confirm_data)
    await CB.team_leave_confirm(cb_confirm, tid, is_owner=False)
    async with get_session() as s:
        check("после подтверждения сотрудника реально нет в команде",
              not await repo.is_team_member(s, tid, EMP))
    txt_bye = cb_confirm.message.answers[-1][0]
    check("прощальное сообщение упоминает ту же ссылку для возврата",
          "ссылк" in txt_bye.lower())

    # ============ 6) вышедший сотрудник возвращается ТОЙ ЖЕ ссылкой ============
    async with get_session() as s:
        got2 = await repo.consume_team_invite(s, token, EMP)
        check("та же (уже использованная) ссылка снова ведёт в кабинет", got2 == tid)
        await repo.add_member(s, tid, EMP, display_name="Сотрудник")
    async with get_session() as s:
        check("сотрудник снова в команде после возврата по той же ссылке",
              await repo.is_team_member(s, tid, EMP))
        members = await repo.list_members(s, tid)
        emp_rows = [m for m in members if m.tg_id == EMP]
        check("после ухода и возврата — ровно ОДНА строка сотрудника, не дубль",
              len(emp_rows) == 1)

    # ============ 7) владелец отзывает ссылку → новый клик выдаёт НОВЫЙ токен ===
    async with get_session() as s:
        await repo.revoke_team_invite(s, token, tid)
    cb3 = FakeCB(OWNER, "team_invite")
    cb3.bot = FakeBot()
    await CB.team_invite(cb3, tid, is_owner=True)
    link3 = cb3.message.answers[-1][0]
    check("после отзыва повторный клик выдаёт НОВУЮ ссылку", link3 != link1)
    async with get_session() as s:
        dead = await repo.consume_team_invite(s, token, 7777)
        check("старая отозванная ссылка больше не работает", dead is None)

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
