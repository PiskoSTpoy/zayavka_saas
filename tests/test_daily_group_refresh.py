# -*- coding: utf-8 -*-
"""СУТОЧНЫЙ ОБХОД ЧАТОВ АККАУНТОВ (daily_group_refresh).

Просьба владельца 10.08: «раз в день тоже включи, что на каждом аккаунте
проверяется список групп, потому что человек может заходить в них».

До этого подбор групп выполнялся ТОЛЬКО в момент подключения аккаунта
(auto_import_on_connect). Менеджер вступает в новые профильные чаты постоянно —
и они не попадали в рассылку, пока владелец не нажимал ручную кнопку. Кнопку
убрали (она и была лишней работой для человека), обход теперь автоматический.

Проверяем главное: новые чаты подхватываются, дублей нет, убранное владельцем
не возвращается, ручная разметка цела.

Запуск: .venv/Scripts/python.exe tests/test_daily_group_refresh.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_dailygrp.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_dailygrp")
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_dailygrp.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus, DestGroup
from app.engine.manager import ENGINE

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


# Список чатов аккаунта. День 1 — три рабочих и один личный.
CHATS = [
    {"group_id": "-1001", "title": "Экскаваторы Москва"},
    {"group_id": "-1002", "title": "Самосвалы МО"},
    {"group_id": "-1003", "title": "Аренда спецтехники СПб"},
    {"group_id": "-9001", "title": "Днюха у Сереги"},
]


class FakeWorker:
    """Отдаёт ровно то, что сейчас лежит в CHATS — имитируем вступление в чаты."""
    def __init__(self):
        self.started = self._started = True
        self.calls = 0
    async def list_groups(self):
        self.calls += 1
        return list(CHATS)
    async def stop(self):
        self.started = self._started = False


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=881, company_name="ОбходТест")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_client_bot(s, tid, "111:AAA", "obhod_bot")   # обход берёт ботовых тенантов
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000000881")
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        await repo.seed_default_categories(s, tid)

    fw = FakeWorker()
    ENGINE._tg_workers[aid] = fw
    ENGINE._acc_tenant[aid] = tid
    # Отчёты владельцу в тесте не шлём — бота нет, а сообщение о новых чатах
    # уходит через _send_plain_report. Подменяем на сбор в список.
    sent: list[str] = []
    async def _fake_report(tenant_id, text):
        sent.append(text)
    ENGINE._send_plain_report = _fake_report

    print("── Шаг 1. Первый обход: подбираются рабочие чаты, личный отсеивается ──")
    st = await ENGINE.daily_group_refresh()
    async with get_session() as s:
        rows = await repo.list_groups(s, tid, Platform.telegram)
    ids = {g.group_id for g in rows}
    check("обход прошёл по тенанту", st["tenants"] >= 1)
    check("рабочие чаты добавлены", {"-1001", "-1002", "-1003"} <= ids)
    check("личный чат («Днюха у Сереги») НЕ добавлен", "-9001" not in ids)
    check("владельцу ушло сообщение о новых чатах",
          any("Новых рабочих групп" in m for m in sent))

    print("\n── Шаг 2. Повторный обход БЕЗ изменений: дублей нет, тишина владельцу ──")
    sent.clear()
    before = len(rows)
    await ENGINE.daily_group_refresh()
    async with get_session() as s:
        rows2 = await repo.list_groups(s, tid, Platform.telegram)
    check("число получателей не выросло (импорт идемпотентен)", len(rows2) == before)
    check("лишнего сообщения владельцу нет — нечего сообщать", sent == [])

    print("\n── Шаг 3. Менеджер вступил в НОВЫЙ чат — обход его подхватывает ──")
    CHATS.append({"group_id": "-1004", "title": "Автокраны Москва"})
    CHATS.append({"group_id": "-9002", "title": "Родительский комитет 3Б"})
    sent.clear()
    await ENGINE.daily_group_refresh()
    async with get_session() as s:
        rows3 = await repo.list_groups(s, tid, Platform.telegram)
    ids3 = {g.group_id for g in rows3}
    check("новый рабочий чат подхвачен сам, без единого нажатия", "-1004" in ids3)
    check("новый личный чат по-прежнему отсеян", "-9002" not in ids3)
    check("владельцу сообщили о находке", any("Новых рабочих групп" in m for m in sent))

    print("\n── Шаг 4. Убранный владельцем чат обход НЕ возвращает ──")
    async with get_session() as s:
        target = next(g for g in await repo.list_groups(s, tid, Platform.telegram)
                      if g.group_id == "-1002")
        gid = target.id
        await repo.remove_group(s, gid, tenant_id=tid)
    await ENGINE.daily_group_refresh()
    async with get_session() as s:
        g = await s.get(DestGroup, gid)
    check("выключённый чат остался выключенным (иначе владелец боролся бы с ботом "
          "по кругу)", g.disabled is True)

    print("\n── Шаг 5. Ручная разметка переживает суточный обход ──")
    async with get_session() as s:
        crew = next(g for g in await repo.list_groups(s, tid, Platform.telegram)
                    if g.group_id == "-1001")
        crew_id = crew.id
        await repo.set_group_role(s, crew_id, "crew", tenant_id=tid)
    await ENGINE.daily_group_refresh()
    async with get_session() as s:
        g = await s.get(DestGroup, crew_id)
    check("роль «только #машинист» цела после обхода", g.is_crew is True)
    check("и метка ручной разметки на месте", g.role_locked is True)

    print("\n── Шаг 6. Админ выгнал нас из чата — рассылка туда прекращается ──")
    # Инцидент 10.08: админ группы «ТРАЛЫ ПЛОЩАДКИ БОРТЫ RF» удалил номер клиента.
    # Обход умел только добавлять, поэтому чат ещё сутки числился рабочим и занимал
    # место в лимите групп на заявку. Теперь пропажа из живого списка = отключение.
    async with get_session() as s:
        kicked = next(g for g in await repo.list_groups(s, tid, Platform.telegram)
                      if g.group_id == "-1003")
        kicked_id = kicked.id
    CHATS[:] = [c for c in CHATS if c["group_id"] != "-1003"]
    sent.clear()
    st6 = await ENGINE.daily_group_refresh()
    async with get_session() as s:
        g = await s.get(DestGroup, kicked_id)
    check("чат, из которого нас удалили, выключён", g.disabled is True)
    check("обход посчитал потерю", st6.get("gone_groups") == 1)
    check("владельцу сказали, что мы больше не в чате",
          any("больше не состоит" in m for m in sent))
    check("и подсказали вероятную причину — заявки не по теме",
          any("не по теме чата" in m for m in sent))

    print("\n── Шаг 7. Аккаунт не поднялся (пустой список) — ничего не отключаем ──")
    # Без этого предохранителя одна неподнятая сессия утром обнулила бы всю
    # рассылку клиента: пустой ответ выглядит как «вышел из всех чатов».
    async with get_session() as s:
        alive_before = [g.group_id for g in await repo.list_groups(s, tid, Platform.telegram)
                        if not g.disabled]
    saved = list(CHATS)
    CHATS[:] = []
    gone = await ENGINE.prune_left_groups(tid, Platform.telegram)
    async with get_session() as s:
        alive_after = [g.group_id for g in await repo.list_groups(s, tid, Platform.telegram)
                       if not g.disabled]
    check("пустой ответ мессенджера проигнорирован", gone == [])
    check("все рабочие чаты на месте", set(alive_after) == set(alive_before))

    print("\n── Шаг 8. Пропала половина с лишним чатов — это сбой, не кик ──")
    # Массовая пропажа похожа на сбой выгрузки. Отключить сотню рабочих групп по
    # ошибке дороже, чем сутки подождать: оставляем как есть и пишем в лог.
    CHATS[:] = [{"group_id": "-9001", "title": "Днюха у Сереги"}]   # ни одного рабочего
    gone8 = await ENGINE.prune_left_groups(tid, Platform.telegram)
    async with get_session() as s:
        alive8 = [g.group_id for g in await repo.list_groups(s, tid, Platform.telegram)
                  if not g.disabled]
    check("массовая пропажа не отключила ничего", gone8 == [])
    check("рабочие чаты уцелели", set(alive8) == set(alive_before))
    CHATS[:] = saved

    ENGINE._tg_workers.pop(aid, None)
    ENGINE._acc_tenant.pop(aid, None)
    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
