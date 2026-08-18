# -*- coding: utf-8 -*-
"""Передача прав владельца (просьба 04.08): владелец назначает владельцем
другого члена команды. Новый владелец получает управление командой/настройками/
подпиской СРАЗУ (без перезапуска бота — app/tenant/runner.py::_only_team читает
tenants.owner_tg_id заново на каждый запрос, а не из переменной, захваченной при
старте бота). Прежний владелец остаётся в команде обычным сотрудником.

Запуск: .venv/Scripts/python.exe tests/test_owner_transfer.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_ownertransfer.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_ownertransfer")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_p = ROOT / "data" / "test_ownertransfer.db"
if _p.exists():
    _p.unlink()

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


class FakeUser:
    def __init__(self, uid): self.id = uid; self.first_name = "Тест"; self.last_name = ""


class FakeMsg:
    def __init__(self, uid, text="", mid=1):
        self.from_user = FakeUser(uid); self.text = text; self.message_id = mid
        self.answers = []
    async def answer(self, text, reply_markup=None, **kw):
        self.answers.append((text, reply_markup)); return FakeMsg(self.from_user.id)


class FakeBot:
    def __init__(self): self.sent = []
    async def send_message(self, chat_id, text, reply_markup=None, **kw):
        self.sent.append((chat_id, text))
    async def get_me(self):
        return type("Me", (), {"username": "test_bot"})()


class FakeCB:
    def __init__(self, uid, data=""):
        self.from_user = FakeUser(uid); self.data = data; self.message = FakeMsg(uid)
        self.bot = FakeBot()
        self.alerts = []
    async def answer(self, text="", show_alert=False):
        if text: self.alerts.append((text, show_alert))


def button_data(markup, label_substr):
    for row in (getattr(markup, "inline_keyboard", None) or []):
        for b in row:
            if label_substr in (b.text or ""):
                return b.callback_data
    return None


def buttons(markup):
    out = []
    for row in (getattr(markup, "inline_keyboard", None) or []):
        for b in row:
            out.append(b.text)
    return out


async def main():
    await init_db()
    from app.tenant import client_bot as CB

    OWNER, MGR, STRANGER = 7001, 8002, 9003

    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=OWNER, company_name="ПередачаТест")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.ensure_owner_member(s, tid, OWNER, display_name="Хозяин")
        await repo.add_member(s, tid, MGR, display_name="Сотрудник")

    # ============ 1) repo.transfer_ownership: базовые проверки ==================
    async with get_session() as s:
        denied_stranger = await repo.transfer_ownership(s, tid, OWNER, STRANGER)
    check("нельзя передать постороннему (не в команде)", denied_stranger is False)
    async with get_session() as s:
        check("владелец не сменился после неудачной попытки",
              (await repo.get_tenant(s, tid)).owner_tg_id == OWNER)

    async with get_session() as s:
        denied_wrong_from = await repo.transfer_ownership(s, tid, STRANGER, MGR)
    check("нельзя передать НЕ будучи текущим владельцем (from_tg_id не совпал)",
          denied_wrong_from is False)

    async with get_session() as s:
        ok_transfer = await repo.transfer_ownership(s, tid, OWNER, MGR)
    check("передача владельцу→менеджеру прошла успешно", ok_transfer is True)
    async with get_session() as s:
        t2 = await repo.get_tenant(s, tid)
        check("Tenant.owner_tg_id обновился", t2.owner_tg_id == MGR)
        members = await repo.list_members(s, tid)
        roles = {m.tg_id: m.role for m in members}
        check("новый владелец имеет role=owner", roles.get(MGR) == "owner")
        check("бывший владелец теперь role=member (не выкинут из команды)",
              roles.get(OWNER) == "member")

    # ============ 2) повторная попытка старым владельцем — отказ (уже не владелец) =
    async with get_session() as s:
        stale_attempt = await repo.transfer_ownership(s, tid, OWNER, OWNER)
    check("бывший владелец больше не может передавать права (уже не владелец)",
          stale_attempt is False)

    # ============ 3) UI: team_owner_ask показывает явное предупреждение ===========
    cb_ask = FakeCB(MGR, f"team_owner:{OWNER}")   # новый владелец (MGR) передаёт обратно
    await CB.team_owner_ask(cb_ask, tid, is_owner=True)
    txt_warn, kb_warn = cb_ask.message.answers[-1]
    check("предупреждение упоминает потерю прав", "теряете" in txt_warn.lower())
    confirm_data = button_data(kb_warn, "Да, передать")
    check("есть кнопка подтверждения", bool(confirm_data))

    # ============ 4) не-владелец не может инициировать передачу ===================
    cb_denied = FakeCB(OWNER, f"team_owner:{MGR}")  # OWNER уже не владелец (member)
    await CB.team_owner_ask(cb_denied, tid, is_owner=False)
    check("не-владельцу отказано алертом", any(a[1] for a in cb_denied.alerts))

    # ============ 5) подтверждение реально передаёт права обратно =================
    cb_confirm = FakeCB(MGR, confirm_data)
    await CB.team_owner_confirm(cb_confirm, tid, is_owner=True)
    async with get_session() as s:
        t3 = await repo.get_tenant(s, tid)
        check("после подтверждения владелец снова OWNER (передали обратно)",
              t3.owner_tg_id == OWNER)
    check("новому владельцу ушло уведомление в ЛС", len(cb_confirm.bot.sent) == 1)
    check("уведомление адресовано именно ему", cb_confirm.bot.sent[0][0] == OWNER)

    # ============ 6) передача самому себе — безопасный no-op, не портит роли ======
    # Реальный баг, пойманный ЭТИМ тестом: from/to указывали на ОДНУ строку
    # TenantMember (один и тот же tg_id) — присвоение role="owner", а следом
    # role="member" на ТОМ ЖЕ объекте стирало первое, и владелец оставался без
    # единой строки с ролью owner (Tenant.owner_tg_id при этом не менялся —
    # рассинхрон таблиц). Чинится ранним выходом при from_tg_id == to_tg_id.
    async with get_session() as s:
        self_transfer = await repo.transfer_ownership(s, tid, OWNER, OWNER)
    check("'передать себе же' — успешный no-op", self_transfer is True)
    async with get_session() as s:
        members2 = await repo.list_members(s, tid)
        owners = [m for m in members2 if m.role == "owner"]
        check("после 'передачи себе' ровно один owner в команде (не потерялся)",
              len(owners) == 1)
        check("этот owner — по-прежнему тот же tg_id", owners[0].tg_id == OWNER)
        t4 = await repo.get_tenant(s, tid)
        check("Tenant.owner_tg_id не изменился", t4.owner_tg_id == OWNER)

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
