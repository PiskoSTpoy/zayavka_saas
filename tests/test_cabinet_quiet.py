# -*- coding: utf-8 -*-
"""ТЕЛЕМЕТРИЯ СЕРВИСА НЕ ДОЛЖНА ПАДАТЬ В КАБИНЕТЫ КЛИЕНТОВ.

Разбор 13.08. Владелец прислал скриншот кабинета клиента, где каждый день
приходили два сообщения от движка:

    📊 Ежедневный рейтинг групп
    whatsapp: активных 2 из 2 …
    Заявки уходят в первую очередь в самые активные чаты.

    👥 Собрал новые контакты из рабочих чатов: 5
    Откуда: WhatsApp +5 …
    Выгрузить таблицей: «📈 Статистика» → «👥 База контактов».

Почему это брак:
  • рейтинг групп ничего от клиента не требует и ни на что не влияет — порядок
    чатов движок выбирает сам, читать эту телеметрию клиенту незачем;
  • сбор контактов — инструмент продвижения САМОГО СЕРВИСА (см.
    test_admin_only_leads.py), клиенту он не принадлежит, а подсказка вела на
    кнопку «👥 База контактов», которая ему закрыта гейтом «только владелец
    сервиса» — то есть совет нажать недоступное.

Просьба владельца: «такие сообщения не должны приходить в кабинеты клиентов,
только отчёт о контактах — в моего бота».

Запуск: .venv/Scripts/python.exe tests/test_cabinet_quiet.py"""
import asyncio
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_cabquiet.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_cabquiet")
os.environ["ADMIN_TG_IDS"] = "6171573474"
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
os.environ.setdefault("REGISTRAR_BOT_TOKEN", "1:AA")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_dbf = ROOT / "data" / "test_cabquiet.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import config, repo
from app.models import Platform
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


ME = 6171573474          # владелец сервиса
CLIENT_A = 1981260522    # владелец конторы-клиента
CLIENT_B = 1981260523


class _MainBot:
    """Главный бот владельца сервиса — ловим, что ему пишут."""

    def __init__(s):
        s.dms = []

    async def send_message(s, chat_id, text, **k):
        s.dms.append((chat_id, text))

    async def send_document(s, chat_id, doc, caption="", reply_markup=None, **k):
        s.dms.append((chat_id, caption))


async def main():
    await init_db()
    from app.engine.manager import ENGINE

    async with get_session() as s:
        # Угловые скобки в названии — намеренно: сводка уходит с parse_mode=HTML,
        # и неэкранированное «<Спецтех>» не дало бы Telegram отправить её вовсе.
        a = await repo.create_tenant(s, owner_tg_id=CLIENT_A,
                                     company_name="СпецТехника-МСК <ООО>")
        b = await repo.create_tenant(s, owner_tg_id=CLIENT_B, company_name="Краны-СПб")
        a_id, b_id = a.id, b.id
        # all_tenants_with_bot берёт только конторы с поднятым кабинетом
        await repo.set_client_bot(s, a_id, "111:AAA", "a_bot")
        await repo.set_client_bot(s, b_id, "222:BBB", "b_bot")

    # Куда бы движок ни писал КЛИЕНТУ — перехватываем.
    to_cabinet: list[tuple[int, str]] = []

    async def fake_plain(tenant_id, text):
        to_cabinet.append((tenant_id, text))

    ENGINE._send_plain_report = fake_plain

    # Сбор лидов не трогаем по-настоящему: важно, КОМУ уходит отчёт.
    async def fake_import(tenant_id):
        n = 5 if tenant_id == a_id else 3
        return {"new": n, "known": 0, "chats": 2, "errors": [],
                "by_platform": {"whatsapp": n}}

    ENGINE.import_leads_all = fake_import

    async with get_session() as s:
        for tid, cnt in ((a_id, 5), (b_id, 3)):
            for i in range(cnt):
                await repo.upsert_max_lead(
                    s, tid, external_id=f"u{tid}_{i}", display_name=f"Иван {i}",
                    source_chat_id="c1", source_chat_title="Чат",
                    sample_text="нужен экскаватор", msg_count=2,
                    platform=Platform.whatsapp)

    print("\n── 1. Суточный сбор контактов: в кабинеты НИЧЕГО ──")
    main_bot = _MainBot()
    RB.set_main_bot(main_bot)
    to_cabinet.clear()
    res = await ENGINE.daily_lead_harvest()
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    check("клиентам в кабинет не ушло ни одного сообщения", to_cabinet == [])
    check("итог по конторам посчитан", res.get("new_leads") == 8)

    print("\n── 2. …а владелец сервиса получил ОДНУ сводку ──")
    check("сводка ушла ровно одним сообщением", len(main_bot.dms) == 1)
    check("получатель — владелец сервиса", main_bot.dms and main_bot.dms[0][0] == ME)
    digest = main_bot.dms[0][1] if main_bot.dms else ""
    check("в сводке обе конторы", "СпецТехника-МСК" in digest and "Краны-СПб" in digest)
    check("угловые скобки в названии экранированы",
          "&lt;ООО&gt;" in digest and "<ООО>" not in digest)
    check("видно, сколько новых у каждой", "+5" in digest and "+3" in digest)
    check("и общий итог за сутки", "за сутки: 8" in digest)

    print("\n── 3. Подсказка ведёт туда, где кнопка ЕСТЬ ──")
    # В главном боте раздел называется «👥 Контакты и рассылка» (leads_panel).
    # «👥 База контактов» — кнопка КАБИНЕТА, и она закрыта клиенту гейтом.
    check("указан раздел главного бота", "Контакты и рассылка" in digest)
    check("нет совета из кабинета «База контактов»", "База контактов" not in digest)
    check("нет пути через «📈 Статистика»", "Статистика" not in digest)

    print("\n── 4. Клиенту не пишем, даже если сводку доставить некуда ──")
    RB.set_main_bot(None)          # главный бот не поднят
    to_cabinet.clear()
    await ENGINE.daily_lead_harvest()
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    check("в кабинет НЕ падаем — там сидит клиент", to_cabinet == [])

    print("\n── 5. Ежедневный рейтинг групп не уходит никому ──")
    async with get_session() as s:
        await repo.add_group(s, a_id, Platform.whatsapp, "g1@g.us", "МСК МО Заявки")
        await repo.bump_activity(s, a_id, Platform.whatsapp, {"g1@g.us": 85})
    main_bot2 = _MainBot()
    RB.set_main_bot(main_bot2)
    to_cabinet.clear()
    await ENGINE._daily_activity_report()
    check("клиенту рейтинг не пришёл", to_cabinet == [])
    check("владельцу сервиса им тоже не мусорим", main_bot2.dms == [])

    print("\n── 6. …но суточная чистка счётчиков активности идёт ──")
    # Отчёт был не единственной работой этой функции: она же вызывает
    # cleanup_activity. Уберёшь вызов целиком — таблица активности будет расти.
    cleaned = {"called": False}
    orig_cleanup = repo.cleanup_activity

    async def spy_cleanup(s, keep_days=30):
        cleaned["called"] = True
        return await orig_cleanup(s, keep_days)

    repo.cleanup_activity = spy_cleanup
    try:
        await ENGINE._daily_activity_report()
    finally:
        repo.cleanup_activity = orig_cleanup
    check("cleanup_activity вызывается", cleaned["called"])

    print("\n── 7. Одиночный режим: отчёт остаётся у владельца конторы ──")
    # ADMIN_TG_IDS пуст — сервис работает как один кабинет, клиент сам себе
    # владелец сервиса. Лишить его отчёта о контактах правка не должна.
    saved = set(config.ADMIN_TG_IDS)
    config.ADMIN_TG_IDS.clear()
    main_bot3 = _MainBot()
    RB.set_main_bot(main_bot3)
    to_cabinet.clear()
    try:
        await ENGINE.daily_lead_harvest()
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
    finally:
        config.ADMIN_TG_IDS.update(saved)
        RB.set_main_bot(None)
    check("в одиночном режиме отчёт приходит владельцу конторы", len(to_cabinet) == 2)
    check("и это прежний текст со ссылкой на его кабинет",
          to_cabinet and "База контактов" in to_cabinet[0][1])
    check("сводка при этом никуда не дублируется", main_bot3.dms == [])

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
