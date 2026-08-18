# -*- coding: utf-8 -*-
"""ТУПИК ВВОДА КОДА TELEGRAM В РЕГИСТРАЦИОННОМ БОТЕ (17.08) — тот же баг, что
чинили в client_bot.py 07.08 (задача #7 «Тупик при вводе кода Telegram»), но
фикс тогда не перенесли в app/registrar/bot.py — у него отдельный, более
наивный хендлер my_account_code для СВОИХ (владельца сервиса) рассылочных
номеров.

Живой случай 17.08: код ввели БЕЗ пробелов («59971»), Telegram аннулировал
код/сессию входа, а старый код бота отвечал одинаково на любую ошибку —
«введите код ещё раз», хотя контекст логина уже уничтожен и повторный ввод
гарантированно бил бы в ту же стену.

Проверяем:
  1. session-lost («сессия истекла») — НЕ зацикливает: сразу предлагает
     начать заново, а не «введите код ещё раз».
  2. code-expired («код истёк») — переотправляет НОВЫЙ код автоматически.
  3. просто неверный код — считает попытки, после третьей предлагает QR.
  4. кнопка «Войти по QR» есть уже на первом экране (ждать 3 провала не нужно).
  5. QR-хендлер (cb_my_account_qr) существует и корректно проверяет админа.

Запуск: .venv/Scripts/python.exe tests/test_registrar_tg_code_deadend.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_regtgdeadend.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_regtgdeadend")
os.environ["ADMIN_TG_IDS"] = "777"
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_regtgdeadend.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus
import app.registrar.bot as rb
from app.engine import telegram_adapter as tg

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class FakeState:
    def __init__(s): s.data = {}
    async def get_data(s): return dict(s.data)
    async def update_data(s, **kw): s.data.update(kw)
    async def set_state(s, st): s.data["_state"] = st
    async def clear(s): s.data = {}


class FakeMsg:
    def __init__(s, text="", uid=777):
        s.text = text
        s.answers = []
        s.deleted = False
        s.from_user = type("U", (), {"id": uid})()
    async def answer(s, t, reply_markup=None, **k):
        s.answers.append(t)
        return FakeMsg()
    async def delete(s):
        s.deleted = True


async def setup_account():
    async with get_session() as s:
        t = await repo.get_or_create_service_tenant(s, 777)
        acc = await repo.add_account(s, t.id, Platform.telegram, "+79990001122")
        return acc.id, t.id


async def main():
    await init_db()
    aid, tid = await setup_account()

    print("── 1. Session-lost НЕ зацикливает — сразу предлагает начать заново ──")
    orig_submit = tg.submit_code
    tg.submit_code = lambda a, c: asyncio.sleep(0, result=type(
        "R", (), {"step": tg.LoginStep.ERROR,
                  "error": "сессия логина истекла, начните заново", "session": None})())
    state = FakeState()
    await state.update_data(account_id=aid, platform="telegram")
    msg = FakeMsg("59971")
    await rb.my_account_code(msg, state)
    check("состояние сброшено (не осталось в MyAcc.code)",
          state.data.get("_state") != rb.MyAcc.code)
    check("ответ объясняет причину, а не просит ввести код ещё раз",
          any("истекла" in a.lower() or "заново" in a.lower() for a in msg.answers))
    check("НЕ содержит буквальной фразы тупика «введите код ещё раз» без объяснения",
          not any(a.strip().startswith("Не принят") and "ещё раз" in a
                  and "истек" not in a.lower() for a in msg.answers))

    print("\n── 2. Code-expired — переотправляет НОВЫЙ код автоматически ──")
    resent = {"called": False}
    async def fake_resend(a):
        resent["called"] = True
        return type("R", (), {"step": tg.LoginStep.NEED_CODE, "error": None})()
    tg.submit_code = lambda a, c: asyncio.sleep(0, result=type(
        "R", (), {"step": tg.LoginStep.ERROR, "error": "код истёк", "session": None})())
    tg.resend_code = fake_resend
    state2 = FakeState()
    await state2.update_data(account_id=aid, platform="telegram")
    msg2 = FakeMsg("11111")
    await rb.my_account_code(msg2, state2)
    check("resend_code был вызван", resent["called"])
    check("сообщение говорит про НОВЫЙ код", any("новый" in a.lower() for a in msg2.answers))

    print("\n── 3. Просто неверный код — считает попытки, после 3-й предлагает QR ──")
    tg.submit_code = lambda a, c: asyncio.sleep(0, result=type(
        "R", (), {"step": tg.LoginStep.ERROR, "error": "неверный код", "session": None})())
    state3 = FakeState()
    await state3.update_data(account_id=aid, platform="telegram")
    for i in range(1, 3):
        msg_i = FakeMsg("00000")
        await rb.my_account_code(msg_i, state3)
        check(f"попытка {i}: остались в MyAcc.code, счётчик вырос",
              state3.data.get("_state") == rb.MyAcc.code
              and state3.data.get("code_attempts") == i)
    msg3 = FakeMsg("00000")
    await rb.my_account_code(msg3, state3)
    check("после 3-й неудачи состояние сброшено", not state3.data.get("_state"))
    check("предложена кнопка QR", any("QR" in a for a in msg3.answers))

    tg.submit_code = orig_submit

    print("\n── 4. Кнопка QR есть уже НА ПЕРВОМ экране запроса кода ──")
    async def fake_begin_login(a, p):
        return type("R", (), {"step": tg.LoginStep.NEED_CODE, "error": None})()
    tg.begin_login = fake_begin_login
    state4 = FakeState()
    msg4 = FakeMsg()
    class Waiter(FakeMsg):
        def __init__(s):
            super().__init__()
            s.edits = []
        async def edit_text(s, t, reply_markup=None, **k):
            s.edits.append((t, reply_markup))
    waiter_holder = {}
    orig_answer = FakeMsg.answer
    async def answer_capture(s, t, reply_markup=None, **k):
        w = Waiter()
        waiter_holder["w"] = w
        return w
    msg4.answer = answer_capture.__get__(msg4)
    await rb._my_account_request_code(msg4, state4, tid, aid, "+79990001122", "telegram")
    w = waiter_holder["w"]
    check("на экране с кодом сразу есть кнопка «Войти по QR»",
          any(rm is not None and "QR" in str(rm) for _, rm in w.edits) or
          any("QR" in t for t, _ in w.edits))

    print("\n── 5. Хендлер cb_my_account_qr существует и проверяет админа ──")
    check("cb_my_account_qr зарегистрирован", callable(rb.cb_my_account_qr))
    class FakeCB:
        def __init__(s, uid):
            s.data = f"myaccqr:{aid}"
            s.from_user = type("U", (), {"id": uid})()
            s.message = FakeMsg()
            s.alerts = []
        async def answer(s, t="", show_alert=False):
            if t: s.alerts.append(t)
    cb_stranger = FakeCB(uid=999)
    st = FakeState()
    await rb.cb_my_account_qr(cb_stranger, st)
    check("чужому (не админу) отказано", any("недоступно" in a.lower() for a in cb_stranger.alerts))

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
