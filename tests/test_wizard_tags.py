# -*- coding: utf-8 -*-
"""Боевой инцидент 04.08 (повторился ДВАЖДЫ): мастер «📢 Разослать заявку» и
быстрый путь «просто написал боту» проверяли только 2 тега (#заявка/#свободно)
через routing.classify(). Текст «#машинист ТРЕБУЕТСЯ МАШИНИСТ...», отправленный
БЕЗ через мастер, получал ВТОРОЙ тег «#заявка» поверх своего (мастер думал, что
тега нет вообще) — route() видел ОБА тега и откатывался к обычной заявке,
которая улетала в 49 технических чатов вместо 8 чатов экипажа.

Проверяем РЕАЛЬНЫЕ обработчики (newreq_got_text, any_text_request), а не только
routing.route() напрямую — баг был именно в client_bot.py, не в routing.py.

Запуск: .venv/Scripts/python.exe tests/test_wizard_tags.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_wizardtags.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_wizardtags")
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_wizardtags.db"
if _dbf.exists():
    _dbf.unlink()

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
    def __init__(self, uid=200, text="", mid=1):
        self.from_user = FakeUser(uid); self.text = text; self.message_id = mid
        self.answers = []
    async def answer(self, text, reply_markup=None, **kw):
        self.answers.append((text, reply_markup)); return FakeMsg(self.from_user.id)
    async def delete(self): pass


def button_data(markup, label_substr):
    for row in (getattr(markup, "inline_keyboard", None) or []):
        for b in row:
            if label_substr in (b.text or ""):
                return b.callback_data
    return None


MACHINIST_TEXT = ("#машинист\nТРЕБУЕТСЯ МАШИНИСТ ЭКСКАВАТОРА, стаж от 5 лет, "
                  "от 700 руб/час, +79856837573")


async def main():
    await init_db()
    from app.tenant import client_bot as CB
    from app.engine.manager import ENGINE
    from app.engine import routing

    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=200, company_name="ТегиТест")
        tid = t.id
        await repo.activate_subscription(s, t.id, days=30)
        await repo.set_send_target(s, tid, 0)
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000000200",
                                     manager_tg_id=200)
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        A = acc.id
        cat = await repo.add_category(s, tid, "Экскаватор", ["экскаватор"])
        # 40 профильных технических чатов (имитация боевых 49) + 8 чатов экипажа
        for i in range(40):
            await repo.add_group(s, tid, Platform.telegram, f"-T{i}", f"экс {i}",
                                 account_id=A, category_id=cat.id)
        for i in range(8):
            await repo.add_group(s, tid, Platform.telegram, f"-C{i}", f"экипаж {i}",
                                 account_id=A, is_crew=True)

    class FakeWorker:
        def __init__(self):
            self.started = self._started = True
            self.sent = []
        async def broadcast(self, text, group_ids, delay=(0, 0)):
            self.sent += list(group_ids)
            return {"ok": len(group_ids), "error": 0, "total": len(group_ids), "failed": []}
        async def stop(self): self.started = self._started = False

    fw = FakeWorker()
    ENGINE._tg_workers[A] = fw; ENGINE._acc_tenant[A] = tid

    try:
        # ============ 0) юнит-проверка самого разрыва: classify() vs classify_all() ==
        tagged, free = routing.classify(MACHINIST_TEXT)
        check("routing.classify() СЛЕПОЙ к #машинист (это и был корень бага)",
              tagged is False and free is False)
        check("routing.classify_all() ВИДИТ #машинист",
              routing.classify_all(MACHINIST_TEXT)["machinist"] is True)

        # ============ 1) мастер «📢 Разослать заявку»: #машинист НЕ дублируется ====
        st = FakeState()
        await st.set_state(CB.ReqFSM.text)
        m1 = FakeMsg(200, MACHINIST_TEXT, 10)
        await CB.newreq_got_text(m1, st, tid)
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        txt1, kb1 = m1.answers[-1]
        check("превью явно называет «МАШИНИСТА» (не обычная заявка)",
              "МАШИНИСТА" in txt1)
        check("превью говорит про чаты ЭКИПАЖА, не 'профильных'",
              "экипажа" in txt1)
        plan_data1 = button_data(kb1, "Разослать")
        check("есть кнопка подтверждения", bool(plan_data1))
        cb1 = type("CB", (), {"data": plan_data1, "from_user": FakeUser(200),
                              "message": m1, "answer": staticmethod(lambda *a, **k: None)})()
        async def _cbanswer(*a, **k): pass
        cb1.answer = _cbanswer
        await CB.plan_confirm(cb1, tid)
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        check("реально ушло РОВНО 8 (чаты экипажа)", len(fw.sent) == 8)
        check("НИ ОДНОГО технического чата 'T*' (был инцидент: 49 штук)",
              not any(g.startswith("-T") for g in fw.sent))
        check("все 8 — именно экипаж 'C*'",
              set(fw.sent) == {f"-C{i}" for i in range(8)})

        # ============ 2) быстрый путь: тот же текст ПРЯМО в чат (без мастера) ========
        fw.sent.clear()
        ENGINE._recent_msgs.clear(); ENGINE._req_chats.clear()
        m2 = FakeMsg(200, MACHINIST_TEXT, 11)
        st2 = FakeState()
        await CB.any_text_request(m2, st2, tid)
        check("быстрый путь ТОЖЕ распознал #машинист (не 'напишите с тегом')",
              any("Готово к рассылке" in a[0] or "МАШИНИСТА" in a[0] for a in m2.answers))
        txt2, kb2 = m2.answers[-1]
        check("быстрый путь: превью тоже называет МАШИНИСТА", "МАШИНИСТА" in txt2)
        plan_data2 = button_data(kb2, "Разослать")
        cb2 = type("CB", (), {})()
        cb2.data = plan_data2; cb2.from_user = FakeUser(200); cb2.message = m2
        async def _cbanswer2(*a, **k): pass
        cb2.answer = _cbanswer2
        await CB.plan_confirm(cb2, tid)
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        check("быстрый путь: реально ушло РОВНО 8 (не 48)", len(fw.sent) == 8)
    finally:
        ENGINE._tg_workers.pop(A, None)
        ENGINE._acc_tenant.pop(A, None)

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
