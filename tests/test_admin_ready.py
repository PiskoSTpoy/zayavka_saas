# -*- coding: utf-8 -*-
"""ЭКРАН «ГОТОВО К ЗАПУСКУ»: включение подготовленного одним нажатием.

Просьба владельца 11.08: «чтобы включить было по щелчку пальцев». За ночь
подготовлено пять вещей, и все они включались вызовом функции из кода — то есть
никак, если не сидеть в терминале. Здесь они собраны на один экран с
переключателями.

Что проверяем:
  • по умолчанию ВСЁ выключено и экран это честно показывает;
  • каждый переключатель включает ровно свою настройку и не трогает соседние;
  • повторное нажатие выключает обратно;
  • посторонний до экрана не добирается вовсе.

Запуск: .venv/Scripts/python.exe tests/test_admin_ready.py"""
import asyncio
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_ready.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_ready")
os.environ["ADMIN_TG_IDS"] = "6171573474"
os.environ["OPEN_ACCESS"] = "0"
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
os.environ.setdefault("REGISTRAR_BOT_TOKEN", "1:AA")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_ready.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Tenant
from app.registrar import bot as RB

ok = fail = 0
ME, STRANGER = 6171573474, 1981260522


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


class FakeUser:
    def __init__(s, uid): s.id = uid


class FakeMsg:
    def __init__(s, uid):
        s.from_user = FakeUser(uid)
        s.answers = []

    async def answer(s, t, reply_markup=None, **k):
        s.answers.append((t, reply_markup))
        return s


class FakeCB:
    def __init__(s, uid, data):
        s.from_user = FakeUser(uid)
        s.data = data
        s.message = FakeMsg(uid)
        s.alerts = []

    async def answer(s, t="", show_alert=False):
        if t:
            s.alerts.append(t)


async def screen():
    m = FakeMsg(ME)
    await RB._render_ready(m, ME)
    return m.answers[-1]


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=ME, company_name="Контора")
        await repo.set_client_bot(s, t.id, "1:AAA", "ready_bot")
        tid = t.id

    print("── 1. По умолчанию всё выключено ──")
    txt, kb = await screen()
    check("экран открывается", bool(txt))
    check("подпись выключена", "📣 <b>Подпись под заявками</b> — ⚪️" in txt)
    check("отклики выключены", "💬 <b>Отклики на заявки</b> — ⚪️" in txt)
    check("второе касание выключено", "🔁 <b>Второе касание в рассылке</b> — ⚪️" in txt)
    check("реф-напоминание выключено", "Напоминание о реферальной программе</b> — ⚪️" in txt)
    check("тихие часы выключены", "выключено у всех" in txt)
    check("предупреждение про клиентов на месте",
          "предупредите клиентов" in txt)

    print("\n── 2. Каждый переключатель включает своё ──")
    await RB.cb_ready_toggle(FakeCB(ME, "rdy_promo"))
    async with get_session() as s:
        check("подпись включилась", (await repo.get_promo(s))["enabled"] is True)
        check("отклики НЕ задеты", await repo.get_track_replies(s) is False)
        check("второе касание НЕ задето", await repo.get_second_touch_days(s) == 0)

    await RB.cb_ready_toggle(FakeCB(ME, "rdy_track"))
    async with get_session() as s:
        check("отклики включились", await repo.get_track_replies(s) is True)
        check("подпись осталась включённой", (await repo.get_promo(s))["enabled"] is True)

    await RB.cb_ready_toggle(FakeCB(ME, "rdy_touch"))
    async with get_session() as s:
        check("второе касание = 5 дней", await repo.get_second_touch_days(s) == 5)

    await RB.cb_ready_toggle(FakeCB(ME, "rdy_ref"))
    async with get_session() as s:
        check("реф-напоминание = 7 дней", await repo.get_referral_nudge_days(s) == 7)

    await RB.cb_ready_toggle(FakeCB(ME, "rdy_watch"))
    async with get_session() as s:
        check("присмотр за каналами включился",
              (await repo.get_setting(s, "watch_channels", "0")) == "1")

    await RB.cb_ready_toggle(FakeCB(ME, "rdy_quiet"))
    async with get_session() as s:
        check("тихие часы 22–08 у конторы",
              await repo.get_quiet_hours(s, tid) == (22, 8))

    print("\n── 3. Экран показывает новое состояние ──")
    txt2, _ = await screen()
    check("подпись отмечена включённой", "Подпись под заявками</b> — 🟢" in txt2)
    check("второе касание с числом дней", "через 5 дн." in txt2)
    check("реф-напоминание с числом дней", "через 7 дн." in txt2)
    check("тихие часы посчитаны по конторам", "у 1 контор" in txt2)

    print("\n── 4. Повторное нажатие выключает ──")
    for data, label in (("rdy_promo", "подпись"), ("rdy_track", "отклики"),
                        ("rdy_touch", "второе касание"), ("rdy_ref", "реф-напоминание"),
                        ("rdy_watch", "присмотр"), ("rdy_quiet", "тихие часы")):
        await RB.cb_ready_toggle(FakeCB(ME, data))
    async with get_session() as s:
        check("подпись выключена", (await repo.get_promo(s))["enabled"] is False)
        check("отклики выключены", await repo.get_track_replies(s) is False)
        check("второе касание выключено", await repo.get_second_touch_days(s) == 0)
        check("реф-напоминание выключено", await repo.get_referral_nudge_days(s) == 0)
        check("тихие часы сняты", await repo.get_quiet_hours(s, tid) == (0, 0))
        check("присмотр за каналами выключен",
              (await repo.get_setting(s, "watch_channels", "0")) == "0")

    print("\n── 5. Посторонний до экрана не доберётся ──")
    cb_bad = FakeCB(STRANGER, "admin_ready")
    await RB.cb_admin_ready(cb_bad)
    check("экран не показан", cb_bad.message.answers == [])
    check("получил отказ", any("администратор" in a.lower() for a in cb_bad.alerts))

    cb_bad2 = FakeCB(STRANGER, "rdy_promo")
    await RB.cb_ready_toggle(cb_bad2)
    async with get_session() as s:
        check("и ничего не переключил", (await repo.get_promo(s))["enabled"] is False)
    check("тоже получил отказ", any("администратор" in a.lower() for a in cb_bad2.alerts))

    print("\n── 6. Неизвестная кнопка не роняет экран ──")
    cb_x = FakeCB(ME, "rdy_чтототакое")
    await RB.cb_ready_toggle(cb_x)
    check("отвечено понятной ошибкой",
          any("неизвестн" in a.lower() for a in cb_x.alerts))

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
