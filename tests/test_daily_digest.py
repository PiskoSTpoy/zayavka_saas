# -*- coding: utf-8 -*-
"""Суточная сводка заявок владельцу-админу в 22:00 (в кабинет-бот, не в чат).
Запуск: .venv/Scripts/python.exe tests/test_daily_digest.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_digest.db'}"
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
_p = ROOT / "data" / "test_digest.db"
if _p.exists():
    _p.unlink()

from app.db import init_db, get_session
from app import repo

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


async def main():
    await init_db()
    from app.engine.manager import ENGINE
    from app.tenant.runner import RUNNER

    OWNER, MGR_A, MGR_B = 777, 111, 222
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=OWNER, company_name="Орг")
        tid = t.id
        # кабинет-бот считается «запущенным» → сводка уходит владельцу
        await repo.set_client_bot(s, tid, "1:AAA", "org_bot")
        await repo.add_member(s, tid, MGR_A, display_name="Саша")
        await repo.add_member(s, tid, MGR_B, display_name="Игорь")
        # заявки за сегодня
        await repo.record_request(s, tid, MGR_A, 1, "srcA", "m1", "Заявка", "Кран", 20)
        await repo.record_request(s, tid, MGR_A, 1, "srcA", "m2", "Заявка", "Самосвал", 15)
        await repo.record_request(s, tid, MGR_B, 2, "srcB", "m3", "Заявка", "Манипулятор", 30)
        await repo.set_request_delivered(s, tid, "srcA", "m1", 18)
        await repo.close_request(s, tid, "srcA", "m1")

    # подменяем отправку владельцу — ловим текст
    sent = {}
    async def _fake_send(tenant_id, text):
        sent["tid"] = tenant_id
        sent["text"] = text
        return True
    RUNNER.send_to_tenant_owner = _fake_send

    await ENGINE._daily_manager_digest()

    check("сводка отправлена нужному тенанту", sent.get("tid") == tid)
    txt = sent.get("text", "")
    # «Всего заявок:» сократилось до «Заявок:» — в шапку добавилась строка
    # «Разослано сообщений», и дублировать слово «всего» дважды подряд ни к чему.
    check("в сводке всего 3 заявки", "Заявок: <b>3</b>" in txt)
    check("в сводке закрыто 1", "закрыто <b>1</b>" in txt)
    check("в сводке открыто 2", "открыто <b>2</b>" in txt)
    check("есть разбивка по менеджерам", "По менеджерам" in txt)
    # Главная цифра сводки: сколько сообщений реально ушло за день. Раньше был
    # только средний охват, и ответа на «сколько разослали» отчёт не давал.
    check("видно, сколько сообщений разослано всего", "Разослано сообщений" in txt)
    check("и сколько разослал каждый менеджер", "сообщений" in txt.split("По менеджерам")[1])
    check("Саша с 2 заявками в сводке", "Саша: 2" in txt)
    check("Игорь с 1 заявкой в сводке", "Игорь: 1" in txt)

    # ── тенант без заявок за день — сводку НЕ шлём ──
    sent.clear()
    async with get_session() as s:
        t2 = await repo.create_tenant(s, owner_tg_id=888, company_name="Пусто")
        await repo.set_client_bot(s, t2.id, "2:BBB", "empty_bot")
    await ENGINE._daily_manager_digest()
    # (первый тенант снова отправит, но проверяем что второй — нет; т.к. _fake_send
    #  ловит последний вызов, а у t2 заявок 0 → он пропущен → sent = от t1)
    check("тенант без заявок за день сводку не получает",
          sent.get("tid") == tid)  # последний с заявками = t1, t2 пропущен

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
