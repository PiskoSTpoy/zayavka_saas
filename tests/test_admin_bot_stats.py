# -*- coding: utf-8 -*-
"""АДМИН-ПАНЕЛЬ: СЧЁТЧИК БОТОВ И СТАТИСТИКА ЗАЯВОК.

Просьба владельца 11.08: «хочу видеть, сколько ботов создаётся в день — у меня
лимит 20 ботов; получать уведомление, когда бот зареган; и смотреть в панели
статистику за день, сколько заявок разослано».

Ключевая тонкость, ради которой заведено поле bot_source: лимит в 20 ботов
тратят ТОЛЬКО боты, созданные нами через BotFather с номера владельца сервиса.
Когда клиент приносит токен собственного бота, слот не расходуется — и считать
их вместе значило бы врать владельцу про остаток.

Запуск: .venv/Scripts/python.exe tests/test_admin_bot_stats.py"""
import asyncio
import datetime as dt
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_adminstats.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_adminstats")
os.environ["ADMIN_TG_IDS"] = "6171573474"
os.environ["OPEN_ACCESS"] = "0"
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
os.environ.setdefault("REGISTRAR_BOT_TOKEN", "1:AA")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_adminstats.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Tenant
from app.registrar import bot as RB

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


ME = 6171573474


class FakeUser:
    def __init__(s, uid):
        s.id = uid
        s.first_name = "Пётр"
        s.last_name = "Клиентов"
        s.username = "petr"


class FakeBot:
    def __init__(s):
        s.dms = []

    async def send_message(s, chat_id, text, **k):
        s.dms.append((chat_id, text))


class FakeMsg:
    def __init__(s, uid):
        s.from_user = FakeUser(uid)
        s.answers = []
        s.bot = FakeBot()

    async def answer(s, t, reply_markup=None, **k):
        s.answers.append((t, reply_markup))
        return s


async def main():
    await init_db()

    print("── 1. Пустой сервис: все 20 слотов свободны ──")
    async with get_session() as s:
        st = await repo.admin_bot_stats(s)
    check("ботов нет", st["total"] == 0)
    check("свободно 20 слотов", st["left"] == 20)
    check("лимит известен", st["limit"] == 20)

    print("\n── 2. Наш бот тратит слот, клиентский — нет ──")
    async with get_session() as s:
        t1 = await repo.create_tenant(s, owner_tg_id=101, company_name="Первая")
        t2 = await repo.create_tenant(s, owner_tg_id=102, company_name="Вторая")
        t3 = await repo.create_tenant(s, owner_tg_id=103, company_name="Третья")
        await repo.set_client_bot(s, t1.id, "1:AAA", "first_zayavki_1_bot",
                                  source="botfather")
        await repo.set_client_bot(s, t2.id, "2:BBB", "second_zayavki_2_bot",
                                  source="botfather")
        await repo.set_client_bot(s, t3.id, "3:CCC", "klient_svoy_bot",
                                  source="manual")
    async with get_session() as s:
        st = await repo.admin_bot_stats(s)
    check("всего ботов 3", st["total"] == 3)
    check("наших (едят лимит) — 2", st["ours"] == 2)
    check("клиентских — 1", st["theirs"] == 1)
    check("свободно 18, а НЕ 17 — чужой бот слот не занял", st["left"] == 18)
    check("за сутки посчитаны все три", st["today"] == 3)
    check("из них наших за сутки — 2", st["today_ours"] == 2)

    print("\n── 3. Старый бот в суточный счётчик не лезет ──")
    async with get_session() as s:
        old = await repo.create_tenant(s, owner_tg_id=104, company_name="Старая")
        await repo.set_client_bot(s, old.id, "4:DDD", "old_zayavki_4_bot",
                                  source="botfather")
        o = await s.get(Tenant, old.id)
        o.bot_created_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=5)
    async with get_session() as s:
        st = await repo.admin_bot_stats(s)
    check("всего стало 4", st["total"] == 4)
    check("за сутки по-прежнему 3", st["today"] == 3)
    check("но слот он занимает — свободно 17", st["left"] == 17)

    print("\n── 4. Замена токена не считается новым ботом ──")
    async with get_session() as s:
        before = (await s.get(Tenant, t1.id)).bot_created_at
        await repo.set_client_bot(s, t1.id, "1:NEWTOKEN", "first_zayavki_1_bot")
        after = (await s.get(Tenant, t1.id)).bot_created_at
    check("дата регистрации не сдвинулась", before == after)
    async with get_session() as s:
        st = await repo.admin_bot_stats(s)
    check("и счётчик ботов не вырос", st["total"] == 4)

    print("\n── 5. Уведомление о регистрации бота ──")
    msg = FakeMsg(ME)
    await RB._notify_admin_new_bot(msg.bot, t1.id, "first_zayavki_1_bot",
                                   "botfather", "Первая", FakeUser(101))
    check("владельцу сервиса пришло", any(c == ME for c, _ in msg.bot.dms))
    txt = msg.bot.dms[-1][1]
    check("сказано, что бот создали мы", "BotFather" in txt)
    check("указан расход слота", "минус один слот" in txt)
    check("виден остаток", "Слотов BotFather" in txt)
    check("виден клиент, который подключился", "Пётр" in txt)
    check("токен в уведомление НЕ попал", "1:NEWTOKEN" not in txt and "AAA" not in txt)

    msg2 = FakeMsg(ME)
    await RB._notify_admin_new_bot(msg2.bot, t3.id, "klient_svoy_bot",
                                    "manual", "Третья", FakeUser(103))
    txt2 = msg2.bot.dms[-1][1]
    check("для клиентского бота сказано, что лимит не тронут",
          "лимит не тронут" in txt2)

    print("\n── 6. Предупреждение, когда слоты на исходе ──")
    async with get_session() as s:
        for i in range(5, 22):     # добиваем до предела
            t = await repo.create_tenant(s, owner_tg_id=200 + i, company_name=f"К{i}")
            await repo.set_client_bot(s, t.id, f"{i}:X", f"k{i}_zayavki_{t.id}_bot",
                                      source="botfather")
    async with get_session() as s:
        st = await repo.admin_bot_stats(s)
    check("слоты кончились", st["left"] == 0)
    msg3 = FakeMsg(ME)
    await RB._notify_admin_new_bot(msg3.bot, t1.id, "x_bot", "botfather", "К", FakeUser(1))
    check("в уведомлении предупреждение о нехватке",
          "заканчива" in msg3.bot.dms[-1][1].lower())

    print("\n── 7. Панель показывает боты и заявки ──")
    async with get_session() as s:
        await repo.record_request(s, t1.id, manager_tg_id=101,
                                  source_account_id=None, source_chat_id="bot:101",
                                  message_id="1", kind="Заявка",
                                  categories="Экскаватор", groups_planned=20)
        rs = await repo.record_request(s, t1.id, manager_tg_id=101,
                                       source_account_id=None, source_chat_id="bot:101",
                                       message_id="2", kind="Заявка",
                                       categories="Трал", groups_planned=10)
        if rs:
            rs.groups_delivered = 10
    async with get_session() as s:
        day = await repo.admin_request_stats(s, days=1)
    check("заявки за сутки посчитаны", day["requests"] == 2)
    check("доставки посчитаны", day["delivered"] == 10)
    check("разбивка по конторам есть", t1.id in day["tenants"])

    panel = FakeMsg(ME)
    await RB._render_admin(panel, ME)
    ptxt = panel.answers[-1][0]
    check("в панели видно число ботов", "Боты кабинетов" in ptxt)
    check("в панели видно свободные слоты", "свободных слотов" in ptxt)
    check("в панели видно заявки за сутки", "Заявки за сутки" in ptxt)
    # Просьба 11.08: считать ОТПРАВЛЕННЫЕ СООБЩЕНИЯ, а не «чаты». Число то же
    # (в каждый чат уходит одно сообщение), но «772 чата» читалось как «столько
    # чатов у нас есть», а владельцу нужен объём отправленного.
    check("объём указан в сообщениях, а не в чатах",
          "сообщени" in ptxt and "чатов" not in ptxt)
    check("склонение сообщений корректное",
          RB._msgs_word(1).endswith("сообщение")
          and RB._msgs_word(2).endswith("сообщения")
          and RB._msgs_word(5).endswith("сообщений")
          and RB._msgs_word(11).endswith("сообщений"))
    check("есть кнопка разбивки по конторам",
          any(b.callback_data == "admin_req"
              for row in panel.answers[-1][1].inline_keyboard for b in row))

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
