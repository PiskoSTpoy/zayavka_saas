# -*- coding: utf-8 -*-
"""РАССЫЛКА И АДМИН-ПАНЕЛЬ — ТОЛЬКО У ВЛАДЕЛЬЦА СЕРВИСА.

Просьба владельца 11.08: «админ-панель и рассылка должны быть видны только мне».

Что было на живой базе в этот момент:
  • 1663 собранных контакта лежали у контор с владельцем tg 1981260522 — не у
    владельца сервиса (6171573474);
  • суточный дайджест с файлом на 1484 контакта и кнопкой «✅ Разослать» уходил
    ЭТОМУ человеку;
  • рассылка при этом уходит с номера владельца СЕРВИСА (lead_sender = +79055535869),
    то есть посторонний мог подставить чужой номер под блокировку;
  • в кабинете каждого клиента были открыты /import_leads, /leads_send_now,
    /lead_offer, /leads_cap, /leads_account и кнопка «👥 База контактов».

Запуск: .venv/Scripts/python.exe tests/test_admin_only_leads.py"""
import asyncio
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_adminonly.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_adminonly")
os.environ["ADMIN_TG_IDS"] = "6171573474"
os.environ["OPEN_ACCESS"] = "0"
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
os.environ.setdefault("REGISTRAR_BOT_TOKEN", "1:AA")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_adminonly.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo, config
from app.models import Platform
from app.registrar import bot as RB
from app.tenant import client_bot as CB

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


ME = 6171573474          # владелец сервиса
STRANGER = 1981260522    # владелец конторы-клиента


class FakeUser:
    def __init__(s, uid):
        s.id = uid
        s.first_name = "Т"
        s.last_name = ""
        s.username = "client"


class FakeMsg:
    def __init__(s, uid, text=""):
        s.from_user = FakeUser(uid)
        s.text = text
        s.answers = []
        s.bot = FakeBot()

    async def answer(s, t, reply_markup=None, **k):
        s.answers.append((t, reply_markup))
        return s


class FakeBot:
    def __init__(s):
        s.dms = []

    async def send_message(s, chat_id, text, **k):
        s.dms.append((chat_id, text))

    async def send_document(s, chat_id, doc, caption="", reply_markup=None, **k):
        s.dms.append((chat_id, caption))


class FakeCB:
    def __init__(s, uid, data=""):
        s.from_user = FakeUser(uid)
        s.data = data
        s.message = FakeMsg(uid)
        s.alerts = []
        s.bot = FakeBot()

    async def answer(s, t="", show_alert=False):
        if t:
            s.alerts.append(t)


def btns(markup):
    if markup is None:
        return []
    return [b.callback_data for row in markup.inline_keyboard for b in row]


async def main():
    await init_db()
    async with get_session() as s:
        mine = await repo.create_tenant(s, owner_tg_id=ME, company_name="Мой сервис")
        theirs = await repo.create_tenant(s, owner_tg_id=STRANGER, company_name="Клиент")
        mine_id, theirs_id = mine.id, theirs.id
        await repo.activate_subscription(s, theirs_id, days=30)

    print("── 1. Кнопка «Разослать» в главном боте ──")
    cb_bad = FakeCB(STRANGER, f"leadsend:{theirs_id}")
    await RB.cb_leads_send(cb_bad)
    check("посторонний рассылку НЕ запускает",
          any("только владельцу сервиса" in a.lower() for a in cb_bad.alerts))
    check("и пайплайн даже не тронут (нет сообщений об отправке)",
          not any("Отправлено" in t for t, _ in cb_bad.message.answers))

    cb_skip = FakeCB(STRANGER, f"leadskip:{theirs_id}")
    await RB.cb_leads_skip(cb_skip)
    check("«Не сегодня» посторонний тоже не жмёт",
          any("только владельцу сервиса" in a.lower() for a in cb_skip.alerts))

    print("\n── 2. Панель контактов и админ-панель ──")
    # /leads постороннему НЕ отвечает вовсе — так команда не выдаёт даже факта
    # своего существования. Это строже, чем вежливый отказ, и менять на «только
    # для администратора» не нужно.
    m_leads = FakeMsg(STRANGER)
    await RB.cmd_leads(m_leads)
    check("/leads постороннему молчит (функция себя не выдаёт)", m_leads.answers == [])

    m_admin = FakeMsg(STRANGER)
    await RB.cmd_admin(m_admin)
    txt = " ".join(t for t, _ in m_admin.answers)
    check("/admin постороннему отказывает", "администратор" in txt.lower())
    check("и панель ему не показана", "Админ-панель" not in txt)

    m_ok_leads = FakeMsg(ME)
    await RB.cmd_leads(m_ok_leads)
    check("а владельцу сервиса /leads открывается", bool(m_ok_leads.answers))

    print("\n── 3. Меню главного бота: чужому кнопок не видно ──")
    m_owner = FakeMsg(ME, "/start")
    await RB.cmd_start(m_owner, _FakeState())
    owner_btns = btns(m_owner.answers[-1][1])
    m_str = FakeMsg(STRANGER, "/start")
    await RB.cmd_start(m_str, _FakeState())
    str_btns = btns(m_str.answers[-1][1])
    check("владельцу сервиса видна «Контакты и рассылка»", "leads_panel" in owner_btns)
    check("владельцу сервиса видна «Админ-панель»", "admin_panel" in owner_btns)
    check("постороннему НЕ видна «Контакты и рассылка»", "leads_panel" not in str_btns)
    check("постороннему НЕ видна «Админ-панель»", "admin_panel" not in str_btns)
    check("но подключение ему доступно — витрина не сломана", "onboard" in str_btns)

    print("\n── 4. Кабинет клиента: раздел лидов закрыт ──")
    cmds = [("import_leads", CB.cmd_import_leads), ("leads_pause", CB.cmd_leads_pause),
            ("leads_resume", CB.cmd_leads_resume), ("leads_cap", CB.cmd_leads_cap),
            ("leads_account", CB.cmd_leads_account), ("lead_offer", CB.cmd_lead_offer),
            ("leads_send_now", CB.cmd_leads_send_now)]
    for name, fn in cmds:
        m = FakeMsg(STRANGER, f"/{name}")
        await fn(m, theirs_id, is_owner=True)      # он ВЛАДЕЛЕЦ своего кабинета
        txt = " ".join(t for t, _ in m.answers)
        check(f"/{name} закрыт даже владельцу кабинета", "владелец сервиса" in txt)

    cb_base = FakeCB(STRANGER, "leads_base")
    await CB.leads_base(cb_base, theirs_id, is_owner=True)
    check("кнопка «База контактов» не пускает",
          any("владелец сервиса" in a for a in cb_base.alerts))

    print("\n── 5. Кнопку клиенту вообще не показываем ──")
    m_stats = FakeMsg(STRANGER)
    await CB._render_stats(m_stats, theirs_id, 7, viewer_id=STRANGER)
    check("в статистике клиента нет кнопки «База контактов»",
          "leads_base" not in btns(m_stats.answers[-1][1]))
    m_stats2 = FakeMsg(ME)
    await CB._render_stats(m_stats2, mine_id, 7, viewer_id=ME)
    check("у владельца сервиса кнопка есть",
          "leads_base" in btns(m_stats2.answers[-1][1]))

    print("\n── 6. Свой кабинет клиент по-прежнему ведёт сам ──")
    # Гейт не должен зацепить обычные функции кабинета.
    m_ok = FakeMsg(STRANGER)
    await CB._render_stats(m_ok, theirs_id, 1, viewer_id=STRANGER)
    check("статистика заявок клиенту доступна", bool(m_ok.answers))
    check("и выгрузка CSV на месте",
          any(d.startswith("stats_csv:") for d in btns(m_ok.answers[-1][1])))

    print("\n── 7. Дайджест контактов уходит владельцу СЕРВИСА ──")
    async with get_session() as s:
        for i in range(3):
            await repo.upsert_max_lead(s, theirs_id, external_id=f"u{i}",
                                       display_name=f"Иван {i}",
                                       source_chat_id="c1", source_chat_title="Чат",
                                       sample_text="нужен экскаватор", msg_count=2,
                                       platform=Platform.max)
    sent = []

    class _MainBot:
        async def send_document(self, chat_id, doc, caption="", reply_markup=None, **k):
            sent.append((chat_id, caption, reply_markup))

    RB.set_main_bot(_MainBot())
    from app.engine.manager import ENGINE
    res = await ENGINE.send_lead_digest(theirs_id)
    check("дайджест доставлен", res.get("sent_via") == "main_bot")
    check("получатель — ВЛАДЕЛЕЦ СЕРВИСА, а не владелец конторы",
          sent and sent[0][0] == ME)
    check("а не tg 1981260522 (тот, кому он уходил раньше)",
          all(x[0] != STRANGER for x in sent))
    RB.set_main_bot(None)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


class _FakeState:
    async def clear(s): pass
    async def set_state(s, *a, **k): pass
    async def update_data(s, **k): pass
    async def get_data(s): return {}
    async def get_state(s): return None


if __name__ == "__main__":
    asyncio.run(main())
