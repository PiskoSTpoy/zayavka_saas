# -*- coding: utf-8 -*-
"""Тег #общий (просьба 04.08): на ОДНОЙ заявке форсирует рассылку по ВСЕМ
подключённым аккаунтам команды — независимо от легаси-тумблера broadcast_all
(тот навсегда и убран из UI, этот разово). Владельцу доступен всегда; менеджеру
— ТОЛЬКО если владелец разрешил ИМЕННО ЕМУ в «👥 Команда» (просьба 04.08,
уточнение: не общий тумблер на всю команду — «кто-то может ошибиться, кто-то
нет» — а разрешение per-человека, TenantMember.can_use_common_tag). Менеджеру
без прав тег молча игнорируется — заявка уходит как обычная, по его же чатам.

Запуск: .venv/Scripts/python.exe tests/test_common_tag.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_commontag.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_commontag")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_p = ROOT / "data" / "test_commontag.db"
if _p.exists():
    _p.unlink()

from app.db import init_db, get_session
from app import repo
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
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids),
                "sent_refs": [{"group_id": g, "ref": f"m{g}"} for g in group_ids]}
    async def list_groups(self):
        return []
    async def stop(self):
        self.started = self._started = False


class _FakeUser:
    def __init__(self, uid): self.id = uid


class _FakeMsgEdit:
    def __init__(self, uid):
        self.from_user = _FakeUser(uid); self.answers = []
    async def edit_text(self, text, reply_markup=None):
        self.answers.append((text, reply_markup))
    async def answer(self, text, reply_markup=None, **kw):
        self.answers.append((text, reply_markup)); return _FakeMsgEdit(self.from_user.id)


class _FakeCB:
    def __init__(self, uid, data=""):
        self.from_user = _FakeUser(uid); self.data = data; self.message = _FakeMsgEdit(uid)
        self.bot = None
        self.alerts = []
    async def answer(self, text="", show_alert=False):
        if text: self.alerts.append((text, show_alert))


def _buttons(markup):
    out = []
    for row in (getattr(markup, "inline_keyboard", None) or []):
        for b in row:
            out.append(b.text)
    return out


def _button_data(markup, label_substr):
    for row in (getattr(markup, "inline_keyboard", None) or []):
        for b in row:
            if label_substr in (b.text or ""):
                return b.callback_data
    return None


async def main():
    await init_db()
    from app.engine.manager import ENGINE
    from app.tenant import client_bot as CB

    OWNER, MGR = 100, 200
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=OWNER, company_name="ОбщийТест")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_send_target(s, tid, 0)
        await repo.ensure_owner_member(s, tid, OWNER, display_name="Владелец")
        await repo.add_member(s, tid, MGR, display_name="Менеджер")
        accO = await repo.add_account(s, tid, Platform.telegram, "+70000000010",
                                      is_source=True, manager_tg_id=OWNER)
        accM = await repo.add_account(s, tid, Platform.telegram, "+70000000020",
                                      manager_tg_id=MGR)
        await repo.set_account_status(s, accO.id, AccountStatus.active)
        await repo.set_account_status(s, accM.id, AccountStatus.active)
        O, M = accO.id, accM.id
        for i in range(2):
            await repo.add_group(s, tid, Platform.telegram, f"-O{i}", f"чат владельца {i}", account_id=O)
        for i in range(2):
            await repo.add_group(s, tid, Platform.telegram, f"-M{i}", f"чат менеджера {i}", account_id=M)

    fwO, fwM = FakeWorker(), FakeWorker()
    ENGINE._tg_workers[O] = fwO; ENGINE._acc_tenant[O] = tid
    ENGINE._tg_workers[M] = fwM; ENGINE._acc_tenant[M] = tid

    async def run(mid, mgr_tg_id, text):
        fwO.sent.clear(); fwM.sent.clear()
        ENGINE._recent_msgs.clear(); ENGINE._req_chats.clear(); ENGINE._cursors.clear()
        ENGINE._last_dispatch = None
        res = await ENGINE.handle_request(tid, chat_id=f"bot:{mgr_tg_id}", message_id=mid,
                                          text=text, manager_tg_id=mgr_tg_id)
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        return set(fwO.sent), set(fwM.sent), res

    try:
        # ============ 1) baseline: обычная заявка = per-manager (регресс) =========
        async with get_session() as s:
            check("у менеджера по умолчанию can_use_common_tag выключен",
                  not await repo.get_member_common_permission(s, tid, MGR))
        so, sm, _ = await run(1, OWNER, "#заявка кран нужен 89261112233")
        check("владелец без #общий: только свои чаты", so == {"-O0", "-O1"} and sm == set())
        so, sm, _ = await run(2, MGR, "#заявка кран нужен 89261112233")
        check("менеджер без #общий: только свои чаты", sm == {"-M0", "-M1"} and so == set())

        # ============ 2) владелец с #общий → ВСЕ чаты команды, всегда ==============
        so, sm, _ = await run(3, OWNER, "#общий #заявка кран нужен 89261112233")
        check("владелец С #общий: чаты владельца получили", so == {"-O0", "-O1"})
        check("владелец С #общий: чаты менеджера ТОЖЕ получили (мимо своих)",
              sm == {"-M0", "-M1"})

        # ============ 3) менеджер БЕЗ личного разрешения → #общий молча игнорируется
        so, sm, res3 = await run(4, MGR, "#общий #заявка кран нужен 89261112233")
        check("менеджер без прав: #общий НЕ сработал — только свои чаты",
              sm == {"-M0", "-M1"} and so == set())

        # ============ 4) владелец разрешает #общий ИМЕННО ЭТОМУ менеджеру ==========
        async with get_session() as s:
            applied = await repo.set_member_common_permission(s, tid, MGR, True)
        check("set_member_common_permission применилось (сотрудник найден)", applied is True)
        so, sm, _ = await run(5, MGR, "#общий #заявка кран нужен 89261112233")
        check("менеджер С личным разрешением: #общий сработал — чаты владельца ТОЖЕ",
              so == {"-O0", "-O1"} and sm == {"-M0", "-M1"})

        # ============ 5) обычная заявка менеджера всё ещё per-manager (без тега) ===
        so, sm, _ = await run(6, MGR, "#заявка без общего тега 89261112233")
        check("менеджер без тега (даже с разрешением) — всё ещё только свои чаты",
              sm == {"-M0", "-M1"} and so == set())

        # ============ 6) владелец отзывает разрешение — менеджер снова заблокирован
        async with get_session() as s:
            await repo.set_member_common_permission(s, tid, MGR, False)
        so, sm, _ = await run(7, MGR, "#общий #заявка кран нужен 89261112233")
        check("после отзыва разрешения: менеджер снова только свои чаты",
              sm == {"-M0", "-M1"} and so == set())

        # ============ 7) #общий комбинируется с #машинист (не только #заявка) ======
        async with get_session() as s:
            await repo.add_group(s, tid, Platform.telegram, "-Ocrew", "экипаж владельца",
                                 account_id=O, is_crew=True)
            await repo.add_group(s, tid, Platform.telegram, "-Mcrew", "экипаж менеджера",
                                 account_id=M, is_crew=True)
        so, sm, res7 = await run(8, OWNER, "#общий #машинист требуется экскаваторщик")
        check("владелец #общий #машинист: ушло в экипаж ОБОИХ", so == {"-Ocrew"} and sm == {"-Mcrew"})

        # ============ 8) confirm=True: превью явно сообщает common/common_applied ===
        ENGINE._recent_msgs.clear(); ENGINE._req_chats.clear()
        res8 = await ENGINE.handle_request(
            tid, chat_id=f"bot:{OWNER}", message_id=9,
            text="#общий #заявка манипулятор 89261112233", manager_tg_id=OWNER, confirm=True)
        check("confirm=True: common=True в ответе", res8.get("common") is True)
        check("confirm=True: common_applied=True для владельца", res8.get("common_applied") is True)
        ENGINE.discard_plan(res8["plan_id"], tenant_id=tid)

        ENGINE._recent_msgs.clear(); ENGINE._req_chats.clear()
        res9 = await ENGINE.handle_request(
            tid, chat_id=f"bot:{MGR}", message_id=10,
            text="#общий #заявка манипулятор 89261112233", manager_tg_id=MGR, confirm=True)
        check("confirm=True: common=True даже если не применился (тег стоял)",
              res9.get("common") is True)
        check("confirm=True: common_applied=False у менеджера без прав (уже отозваны)",
              res9.get("common_applied") is False)
        ENGINE.discard_plan(res9["plan_id"], tenant_id=tid)

        # ============ 9) настройки рассылки БОЛЬШЕ НЕ содержат тумблеры охвата ======
        cb_owner_pace = _FakeCB(OWNER)
        await CB._render_pacing(cb_owner_pace, tid, is_owner=True)
        btns_pace = _buttons(cb_owner_pace.message.answers[-1][1])
        check("тумблера «Во ВСЕ чаты всех менеджеров» в настройках больше нет (просьба 04.08)",
              not any("Во ВСЕ чаты" in b for b in btns_pace))
        check("тумблера «Разрешить #общий сотрудникам» (тенант-вайд) больше нет",
              not any("Разрешить #общий" in b for b in btns_pace))

        # ============ 10) UI: разрешение #общий per-человека в «👥 Команда» =========
        async with get_session() as s:
            await repo.set_member_common_permission(s, tid, MGR, False)  # чистый старт

        cb_team = _FakeCB(OWNER)
        await CB._render_team(cb_team.message, tid, cb_team.bot)
        txt_team, kb_team = cb_team.message.answers[-1]
        check("в команде видна кнопка «🌐 #общий» для менеджера",
              any("#общий" in b and "Менеджер" in b for b in _buttons(kb_team)))
        toggle_data = _button_data(kb_team, "#общий: Менеджер")
        check("нашли callback_data кнопки", bool(toggle_data))

        # менеджер не может выдать право сам себе
        cb_denied = _FakeCB(MGR, toggle_data)
        await CB.team_toggle_common(cb_denied, tid, is_owner=False)
        check("не-владельцу отказано менять чужое право", any(a[1] for a in cb_denied.alerts))
        async with get_session() as s:
            check("право не изменилось от чужой попытки",
                  not await repo.get_member_common_permission(s, tid, MGR))

        # владелец включает через UI
        cb_toggle_on = _FakeCB(OWNER, toggle_data)
        await CB.team_toggle_common(cb_toggle_on, tid, is_owner=True)
        async with get_session() as s:
            check("владелец включил #общий менеджеру через кнопку в команде",
                  await repo.get_member_common_permission(s, tid, MGR))
        txt_after, kb_after = cb_toggle_on.message.answers[-1]
        check("после включения кнопка показывает ✅", any(
            b.startswith("✅") and "#общий" in b for b in _buttons(kb_after)))
        check("в списке команды видна пометка «#общий разрешён»",
              "🌐#общий разрешён" in txt_after)

        # владелец выключает обратно тем же тапом (toggle)
        cb_toggle_off = _FakeCB(OWNER, toggle_data)
        await CB.team_toggle_common(cb_toggle_off, tid, is_owner=True)
        async with get_session() as s:
            check("повторный тап выключил #общий обратно",
                  not await repo.get_member_common_permission(s, tid, MGR))
    finally:
        ENGINE._tg_workers.pop(O, None); ENGINE._acc_tenant.pop(O, None)
        ENGINE._tg_workers.pop(M, None); ENGINE._acc_tenant.pop(M, None)
        ENGINE._pending_plans.clear()

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
