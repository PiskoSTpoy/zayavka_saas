# -*- coding: utf-8 -*-
"""ИНВЕНТАРИЗАЦИЯ ИНТЕРФЕЙСА: прогоняем РЕАЛЬНЫЕ обработчики бота как пользователь.

Проверяем не «по коду видно», а фактическим вызовом: какие кнопки видит человек,
что происходит по нажатию, доходят ли данные до рассылки.

Запуск: .venv/Scripts/python.exe tests/test_bot_ui.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_botui.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_botui")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_p = ROOT / "data" / "test_botui.db"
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
    def __init__(self, uid=100, text="", mid=1):
        self.from_user = FakeUser(uid); self.text = text; self.message_id = mid
        self.answers = []          # [(text, markup)]
    async def answer(self, text, reply_markup=None, **kw):
        self.answers.append((text, reply_markup)); return FakeMsg(self.from_user.id)
    async def delete(self): pass


class FakeCB:
    def __init__(self, uid=100, data=""):
        self.from_user = FakeUser(uid); self.data = data; self.message = FakeMsg(uid)
        self.alerts = []
        self.bot = None
    async def answer(self, text="", show_alert=False):
        if text: self.alerts.append(text)


class FakeWorker:
    def __init__(self):
        self.started = self._started = True
        self.sent = []
    async def broadcast(self, text, group_ids, delay=(0, 0)):
        self.sent += list(group_ids)
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids)}
    async def list_groups(self): return []
    async def stop(self): self.started = self._started = False


def buttons(markup):
    out = []
    for row in (getattr(markup, "inline_keyboard", None) or []):
        for b in row:
            out.append(b.text)
    return out


def button_data(markup, label_substr):
    """callback_data кнопки, чей текст содержит label_substr (для симуляции тапа)."""
    for row in (getattr(markup, "inline_keyboard", None) or []):
        for b in row:
            if label_substr in (b.text or ""):
                return b.callback_data
    return None


async def main():
    await init_db()
    from app.tenant import client_bot as CB
    from app.engine.manager import ENGINE

    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=100, company_name="СпецТех")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_send_target(s, tid, 0)

    # ── 1. /start владельца: что он видит ──
    m = FakeMsg(100, "/start")
    await CB.start(m, FakeState(), tid, is_owner=True)
    txt, kb = m.answers[-1]
    btns = buttons(kb)
    check("в меню есть «Разослать заявку»", any("Разослать заявку" in b for b in btns))
    check("кнопка рассылки — первая (главное действие)", "Разослать заявку" in btns[0])
    check("в меню НЕТ чата-источника", not any("источник" in b.lower() for b in btns))
    check("в меню НЕТ чата отчётов", not any("отчёт" in b.lower() for b in btns))
    check("приветствие объясняет: пишите заявку сюда", "напишите сюда" in txt.lower()
          or "разослать заявку" in txt.lower())
    check("владелец видит «Команда»", any("Команда" in b for b in btns))

    # ── 2. «📢 Разослать заявку» БЕЗ подключённого аккаунта ──
    cb = FakeCB(100, "newreq")
    await CB.newreq_start(cb, FakeState(), tid)
    txt2, kb2 = cb.message.answers[-1]
    check("без аккаунта мастер не запускается, а объясняет",
          "Подключить аккаунт" in txt2)

    # ── 3. подключаем аккаунт владельца и его чаты ──
    async with get_session() as s:
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000000001",
                                     manager_tg_id=100)
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        A = acc.id
        for i in range(3):
            await repo.add_group(s, tid, Platform.telegram, f"-A{i}", f"чат {i}", account_id=A)
    fw = FakeWorker()
    ENGINE._tg_workers[A] = fw; ENGINE._acc_tenant[A] = tid

    # ── 4. мастер запускается и просит текст ──
    st = FakeState()
    cb = FakeCB(100, "newreq")
    await CB.newreq_start(cb, st, tid)
    txt3, _ = cb.message.answers[-1]
    check("мастер просит текст заявки", "текст заявки" in txt3.lower())
    check("мастер показывает пример", "#заявка" in txt3)
    check("состояние мастера включилось", st.st is not None)

    # ── 5. вводим текст в мастере → ПРЕДПРОСМОТР (просьба 04.08), потом подтверждаем ──
    fw.sent.clear()
    m2 = FakeMsg(100, "Экскаватор-погрузчик завтра, Одинцово, 2 смены, 89261112233", 10)
    await CB.newreq_got_text(m2, st, tid)
    check("состояние мастера сброшено", st.st is None)
    txt_preview, kb_preview = m2.answers[-1]
    check("тег дописывать не нужно — бот сам довёл текст до предпросмотра "
          "(не «это не заявка»)", "Готово к рассылке" in txt_preview)
    check("сначала ПРЕДПРОСМОТР, а не мгновенная рассылка", "Готово к рассылке" in txt_preview)
    check("рассылка НЕ ушла до подтверждения", fw.sent == [])
    plan_data = button_data(kb_preview, "Разослать")
    check("есть кнопка «✅ Разослать»", bool(plan_data))
    cb_go = FakeCB(100, plan_data)
    await CB.plan_confirm(cb_go, tid)
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    check("после тапа «Разослать» заявка из мастера реально ушла в чаты",
          set(fw.sent) == {"-A0", "-A1", "-A2"})

    # ── 6. короткий текст мастер не пропускает ──
    st2 = FakeState(); await st2.set_state(CB.ReqFSM.text)
    fw.sent.clear()
    m3 = FakeMsg(100, "кран", 11)
    await CB.newreq_got_text(m3, st2, tid)
    check("слишком короткую заявку не рассылаем", fw.sent == [])
    check("объяснили, что написать подробнее",
          any("подробнее" in a[0].lower() for a in m3.answers))

    # ── 7. быстрый путь: просто написал боту с тегом → тоже сначала предпросмотр ──
    ENGINE._recent_msgs.clear(); ENGINE._req_chats.clear()
    fw.sent.clear()
    m4 = FakeMsg(100, "#заявка автокран 25 тонн на пятницу 89261114455", 12)
    await CB.any_text_request(m4, FakeState(), tid)
    txt_preview4, kb_preview4 = m4.answers[-1]
    check("быстрый путь тоже даёт предпросмотр (не мгновенно)", "Готово к рассылке" in txt_preview4)
    check("рассылка НЕ ушла до подтверждения", fw.sent == [])
    plan_data4 = button_data(kb_preview4, "Разослать")
    cb_go4 = FakeCB(100, plan_data4)
    await CB.plan_confirm(cb_go4, tid)
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    check("после подтверждения заявка с тегом ушла", set(fw.sent) == {"-A0", "-A1", "-A2"})

    # ── 8. текст без тега — подсказка, а не молчание ──
    fw.sent.clear()
    m5 = FakeMsg(100, "привет", 13)
    await CB.any_text_request(m5, FakeState(), tid)
    check("без тега не рассылаем", fw.sent == [])
    check("бот не молчит, а подсказывает", m5.answers and "Разослать заявку" in m5.answers[-1][0])

    # ── 9. во время другого диалога (ввод кода) заявку не перехватываем ──
    fw.sent.clear()
    busy = FakeState(); await busy.set_state(CB.Connect.code)
    m6 = FakeMsg(100, "#заявка не должно уйти сейчас 89261110000", 14)
    await CB.any_text_request(m6, busy, tid)
    check("во время ввода кода заявка не перехватывается", fw.sent == [] and not m6.answers)

    # ── 10. команда: экран показывает лимит мест ──
    cbt = FakeCB(100, "team"); cbt.bot = None
    await CB._render_team(cbt.message, tid, None)
    txt_t, kb_t = cbt.message.answers[-1]
    check("экран команды показывает лимит 5", "из 5" in txt_t)
    check("есть кнопка пригласить", any("Пригласить" in b for b in buttons(kb_t)))

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
