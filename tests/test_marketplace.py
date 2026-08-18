# -*- coding: utf-8 -*-
"""Бот-маркетплейс подписок (просьба 04.08, прототип по образцу конкурента
Yellty): человек подписывается на категории техники, тап переключает подписку
(✅ в списке = подписан), а /testpush реально рассылает всем подписчикам
категории — проверяем, что механизм push действительно работает, а не только
что данные сохранились в базе.

Запуск: .venv/Scripts/python.exe tests/test_marketplace.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_marketplace.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_marketplace")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
os.environ["MARKETPLACE_TENANT_ID"] = "1"
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_p = ROOT / "data" / "test_marketplace.db"
if _p.exists():
    _p.unlink()

from app.db import init_db, get_session
from app import repo
from app import config as _cfg

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class FakeUser:
    def __init__(self, uid): self.id = uid; self.first_name = "Тест"; self.last_name = ""


class FakeBot:
    def __init__(self):
        self.sent = []       # [(tg_id, text)]
        self.fail_for = set()
    async def send_message(self, chat_id, text, **kw):
        if chat_id in self.fail_for:
            raise RuntimeError("blocked bot")
        self.sent.append((chat_id, text))


class FakeMsg:
    def __init__(self, uid, text="", bot=None):
        self.from_user = FakeUser(uid); self.text = text; self.bot = bot or FakeBot()
        self.answers = []
    async def answer(self, text, reply_markup=None, **kw):
        self.answers.append((text, reply_markup)); return FakeMsg(self.from_user.id, bot=self.bot)


class FakeCB:
    def __init__(self, uid, data=""):
        self.from_user = FakeUser(uid); self.data = data; self.message = FakeMsg(uid)
        self.alerts = []
    async def answer(self, text="", show_alert=False):
        if text: self.alerts.append((text, show_alert))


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
    _cfg.ADMIN_TG_IDS.add(9999)   # для теста /testpush
    from app.marketplace import bot as MKT

    OWNER, SUB1, SUB2, ADMIN = 1001, 2002, 3003, 9999

    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=OWNER, company_name="МаркетТест")
        tid = t.id
        cat1 = await repo.add_category(s, tid, "Экскаватор", ["экскаватор"])
        cat2 = await repo.add_category(s, tid, "Автокран", ["автокран", "кран"])
    _cfg.MARKETPLACE_TENANT_ID = tid

    try:
        # ============ 1) /start регистрирует подписчика и показывает грид ==========
        m1 = FakeMsg(SUB1, "/start")
        await MKT.start(m1)
        check("два сообщения: приветствие + грид категорий", len(m1.answers) == 2)
        grid_txt, grid_kb = m1.answers[-1]
        btns = buttons(grid_kb)
        check("в гриде есть Экскаватор", any("Экскаватор" in b for b in btns))
        check("в гриде есть Автокран", any("Автокран" in b for b in btns))
        check("свежий подписчик — 0 подписок в тексте", "0" in grid_txt)
        async with get_session() as s:
            from app.models import MarketplaceSubscriber
            row = await s.get(MarketplaceSubscriber, SUB1)
            check("mkt_ensure_subscriber реально сохранил подписчика в базе",
                  row is not None)

        # ============ 2) тап по категории — подписка + подтверждение + ✅ в гриде ===
        cat1_cb = button_data(grid_kb, "Экскаватор")
        cb1 = FakeCB(SUB1, cat1_cb)
        await MKT.toggle_category(cb1)
        check("алерт подтверждает подписку", any("Теперь вы будете получать" in a[0]
                                                  for a in cb1.alerts))
        async with get_session() as s:
            subs = await repo.mkt_my_subscriptions(s, SUB1)
        check("подписка реально сохранена", subs == {1})
        # _safe_edit пытается msg.edit_text — у FakeMsg такого нет → уйдёт в .answer()
        last_txt, last_kb = cb1.message.answers[-1]
        check("после подписки в гриде у Экскаватора чекбокс",
              any(b.startswith("✅") and "Экскаватор" in b for b in buttons(last_kb)))

        # ============ 3) повторный тап — отписка ====================================
        cb2 = FakeCB(SUB1, cat1_cb)
        await MKT.toggle_category(cb2)
        check("алерт подтверждает отписку", any("отписались" in a[0] for a in cb2.alerts))
        async with get_session() as s:
            subs2 = await repo.mkt_my_subscriptions(s, SUB1)
        check("подписка реально снята", subs2 == set())

        # ============ 4) второй подписчик подписывается на ТУ ЖЕ категорию ==========
        m2 = FakeMsg(SUB2, "/start")
        await MKT.start(m2)
        grid2_txt, grid2_kb = m2.answers[-1]
        cat1_cb_2 = button_data(grid2_kb, "Экскаватор")
        cb3 = FakeCB(SUB2, cat1_cb_2)
        await MKT.toggle_category(cb3)
        # SUB1 подписывается заново тоже на Экскаватор (для проверки push нескольким)
        cb4 = FakeCB(SUB1, cat1_cb)
        await MKT.toggle_category(cb4)
        async with get_session() as s:
            recipients = await repo.mkt_subscribers_for_category(s, 1)
        check("на категорию 'Экскаватор' подписаны оба", set(recipients) == {SUB1, SUB2})

        # ============ 5) /testpush реально доставляет подписчикам ====================
        shared_bot = FakeBot()
        m_admin = FakeMsg(ADMIN, "/testpush 1 Нужен экскаватор на завтра, Мытищи", bot=shared_bot)
        await MKT.test_push(m_admin)
        check("push ушёл ровно двум подписчикам", len(shared_bot.sent) == 2)
        check("получатели — именно SUB1 и SUB2",
              {tg for tg, _ in shared_bot.sent} == {SUB1, SUB2})
        check("текст заявки долетел до подписчика",
              any("Мытищи" in txt for _, txt in shared_bot.sent))
        check("отчёт админу называет категорию и число доставленных",
              "Экскаватор" in m_admin.answers[-1][0] and "доставлено 2" in m_admin.answers[-1][0])

        # ============ 6) не-админ не может дёрнуть /testpush =========================
        m_stranger = FakeMsg(SUB1, "/testpush 1 подделка")
        await MKT.test_push(m_stranger)
        check("не-админу отказано", "только для администратора" in m_stranger.answers[-1][0].lower())

        # ============ 7) один из подписчиков заблокировал бота — остальным всё равно доходит
        shared_bot.fail_for.add(SUB1)
        shared_bot.sent.clear()
        m_admin2 = FakeMsg(ADMIN, "/testpush 1 ещё заявка", bot=shared_bot)
        await MKT.test_push(m_admin2)
        check("доставлено только тому, кто не заблокировал (1 из 2)",
              len(shared_bot.sent) == 1 and shared_bot.sent[0][0] == SUB2)
        check("отчёт честно показывает 1 ошибку",
              "ошибок 1" in m_admin2.answers[-1][0])

        # ============ 8) notify_subscribers() — точка будущей интеграции с движком ===
        shared_bot.fail_for.clear(); shared_bot.sent.clear()
        res = await MKT.notify_subscribers(2, "Автокран", "нужен кран 25т", shared_bot)
        check("notify_subscribers: категория без подписчиков — 0 доставок", res["total"] == 0)
        cb5 = FakeCB(SUB1, button_data(grid_kb, "Автокран"))
        await MKT.toggle_category(cb5)
        res2 = await MKT.notify_subscribers(2, "Автокран", "нужен кран 25т", shared_bot)
        check("notify_subscribers: после подписки push реально уходит",
              res2["ok"] == 1 and shared_bot.sent[0][0] == SUB1)
    finally:
        _cfg.ADMIN_TG_IDS.discard(9999)

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
