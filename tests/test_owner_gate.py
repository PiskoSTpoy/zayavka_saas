# -*- coding: utf-8 -*-
"""НАСТРОЙКИ КОНТОРЫ МЕНЯЕТ ТОЛЬКО ВЛАДЕЛЕЦ.

Находка инвентаризации 10.08: ни один из 28 обработчиков групп, категорий и
настроек рассылки не проверял права, хотя middleware кабинета признак владельца
прокидывает, а в полутора десятках других мест файла проверка стоит. Любой
приглашённый сотрудник мог одной кнопкой убрать всех получателей конторы или
переставить лимит групп на заявку — то есть выключить рассылку всем коллегам.

Проверяется НЕ логика функции в отрыве, а весь путь через настоящий aiogram:
Dispatcher с той же расстановкой middleware, что в runner.py, реальный
Update с callback_query. Иначе проверка ничего не стоит: гейт живёт в
outer_middleware роутера, а признак владельца ставит middleware диспетчера —
порядок их выполнения нужно доказать, а не предположить.

Запуск: .venv/Scripts/python.exe tests/test_owner_gate.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_ownergate.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_ownergate")
os.environ["OPEN_ACCESS"] = ""          # тестовый рубильник доступа ВЫКЛЮЧЕН
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_ownergate.db"
if _dbf.exists():
    _dbf.unlink()

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.types import Update, CallbackQuery, User, Chat, Message
from datetime import datetime

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, DestGroup
from app.tenant.client_bot import build_client_router

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class FakeSession(BaseSession):
    """Сеть не трогаем: записываем, что бот пытался отправить."""
    def __init__(self):
        super().__init__()
        self.calls = []
    async def close(self): pass
    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        # answerCallbackQuery и sendMessage должны вернуть что-то правдоподобное
        return True
    async def stream_content(self, *a, **kw):
        yield b""


OWNER_ID = 5001
MEMBER_ID = 5002


def make_update(uid: int, data: str, upd_id: int) -> Update:
    user = User(id=uid, is_bot=False, first_name="Тест")
    chat = Chat(id=uid, type="private")
    msg = Message(message_id=upd_id, date=datetime.now(), chat=chat, from_user=user)
    cb = CallbackQuery(id=str(upd_id), from_user=user, chat_instance="ci", data=data, message=msg)
    return Update(update_id=upd_id, callback_query=cb)


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=OWNER_ID, company_name="ГейтТест")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.add_member(s, tid, MEMBER_ID, "Сотрудник")
        g = await repo.add_group(s, tid, Platform.telegram, "gX", "Экскаваторы Москва")
        gid = g.id

    session = FakeSession()
    bot = Bot(token="123456789:AAExampleTokenForTestsOnly_ABCDEFGHIJKL", session=session)
    dp = Dispatcher()

    # Тот же middleware доступа и в том же месте, что в runner.py:175-176.
    async def _only_team(handler, event, data):
        uid = int(getattr(data.get("event_from_user"), "id", 0) or 0)
        allowed = uid == OWNER_ID
        if not allowed:
            async with get_session() as s:
                allowed = await repo.is_team_member(s, tid, uid)
        if not allowed:
            return None
        data["is_owner"] = (uid == OWNER_ID)
        from app.tenant.client_bot import set_request_owner
        set_request_owner(data["is_owner"])
        return await handler(event, data)

    dp.message.middleware(_only_team)
    dp.callback_query.middleware(_only_team)
    dp.include_router(build_client_router())
    dp.workflow_data.update(tenant_id=tid)

    print("── 1. Сотрудник пытается убрать получателя конторы ──")
    await dp.feed_update(bot, make_update(MEMBER_ID, f"revdel:{gid}:0", 1))
    async with get_session() as s:
        row = await s.get(DestGroup, gid)
    check("получатель НЕ убран сотрудником", row.disabled is False)

    print("\n── 2. Сотрудник пытается переставить лимит групп на заявку ──")
    async with get_session() as s:
        before = (await repo.get_tenant(s, tid)).send_per_request
    await dp.feed_update(bot, make_update(MEMBER_ID, "pace_t:50", 2))
    async with get_session() as s:
        after = (await repo.get_tenant(s, tid)).send_per_request
    check("лимит рассылки НЕ изменён сотрудником", before == after)

    print("\n── 3. Сотрудник пытается сменить роль чата ──")
    await dp.feed_update(bot, make_update(MEMBER_ID, f"groleset:crew:{gid}:0", 3))
    async with get_session() as s:
        row = await s.get(DestGroup, gid)
    check("роль чата НЕ изменена сотрудником", row.is_crew is False)

    print("\n── 4. Владелец делает то же самое — всё проходит ──")
    await dp.feed_update(bot, make_update(OWNER_ID, f"groleset:crew:{gid}:0", 4))
    async with get_session() as s:
        row = await s.get(DestGroup, gid)
    check("владелец роль меняет", row.is_crew is True)

    await dp.feed_update(bot, make_update(OWNER_ID, "pace_t:50", 5))
    async with get_session() as s:
        after_owner = (await repo.get_tenant(s, tid)).send_per_request
    check("владелец лимит меняет", after_owner == 50)

    await dp.feed_update(bot, make_update(OWNER_ID, f"revdel:{gid}:0", 6))
    async with get_session() as s:
        row = await s.get(DestGroup, gid)
    check("владелец получателя убирает", row.disabled is True)

    print("\n── 5. Просмотр сотруднику по-прежнему доступен ──")
    calls_before = len(session.calls)
    await dp.feed_update(bot, make_update(MEMBER_ID, "groups", 7))
    check("экран «Группы и категории» сотруднику открывается",
          len(session.calls) > calls_before)

    print("\n── 6. Посторонний не проходит вообще ──")
    async with get_session() as s:
        row_before = (await s.get(DestGroup, gid)).is_crew
    await dp.feed_update(bot, make_update(999999, f"groleset:normal:{gid}:0", 8))
    async with get_session() as s:
        row_after = (await s.get(DestGroup, gid)).is_crew
    check("чужой человек ничего не меняет", row_before == row_after)

    await bot.session.close()
    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
