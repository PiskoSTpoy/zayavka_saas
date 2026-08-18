# -*- coding: utf-8 -*-
"""Надёжность подъёма кабинет-бота: is_bot_live честно отражает живость поллинга;
битый токен НЕ рапортует «поднят»; мёртвая задача вычищается и поднимается заново;
_wait_bot_live дожидается реальной живости. Корневой фикс «создал бота — тишина».
Запуск: .venv/Scripts/python.exe tests/test_bot_selfheal.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_selfheal.db'}"
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_selfheal.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session
from app import repo

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class _FakeSession:
    async def close(self):
        return None


class _GoodBot:
    """Бот с валидным токеном: get_me проходит."""
    def __init__(self, *a, **k):
        self.session = _FakeSession()
    async def get_me(self):
        class _Me:
            username = "good_bot"
        return _Me()


class _BadBot:
    """ОТОЗВАННЫЙ токен: Telegram отвечает 401 Unauthorized.

    Важно бросать именно TelegramUnauthorizedError, а не абстрактный RuntimeError:
    с 01.08 код РАЗЛИЧАЕТ «токен отозван» (не стартуем) и «нет связи» (стартуем,
    polling переподключится). Обобщённое исключение проверяло бы не тот контракт —
    и пропустило бы регресс, из-за которого при обрыве сети кабинет не поднимался.
    """
    def __init__(self, *a, **k):
        self.session = _FakeSession()
    async def get_me(self):
        from aiogram.exceptions import TelegramUnauthorizedError
        raise TelegramUnauthorizedError(method=None, message="Unauthorized")


class _MW:
    def middleware(self, fn):
        return None


class _FakeDisp:
    """Диспетчер без сети: start_polling просто живёт, апдейты не тянет."""
    def __init__(self, *a, **k):
        self._data = {}
        self.message = _MW()
        self.callback_query = _MW()
    def __setitem__(self, k, v):
        self._data[k] = v
    def include_router(self, r):
        return None
    async def start_polling(self, bot, handle_signals=False):
        await asyncio.sleep(3600)


async def main():
    await init_db()
    from app.tenant import runner as runner_mod
    from app.tenant.runner import RUNNER

    # ── 1) is_bot_live: пусто -> False ──
    check("нет записи -> is_bot_live False", not RUNNER.is_bot_live(4242))

    # ── 2) живая задача -> True, мёртвая -> False ──
    live = asyncio.create_task(asyncio.sleep(3600))
    RUNNER._bots[701] = (_GoodBot(), live)
    check("живой поллинг -> is_bot_live True", RUNNER.is_bot_live(701))

    dead = asyncio.create_task(asyncio.sleep(0))
    await asyncio.sleep(0.02)  # дать задаче завершиться
    RUNNER._bots[702] = (_GoodBot(), dead)
    check("мёртвая задача -> is_bot_live False", not RUNNER.is_bot_live(702))
    live.cancel()
    RUNNER._bots.pop(701, None)
    RUNNER._bots.pop(702, None)

    # тенант с владельцем — иначе бот не поднимется (защита доступа)
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=42, company_name="Орг")
        tid = t.id

    # ── 3) битый токен: НЕ рапортуем успех и не оседаем в реестре ──
    runner_mod.Bot = _BadBot
    started = await RUNNER.start_tenant_bot(tid, "bad:token")
    check("битый токен -> start_tenant_bot False", started is False)
    check("битый бот не осел в реестре (не показывался бы живым)",
          not RUNNER.is_bot_live(tid) and tid not in RUNNER._bots)

    # ── 4) валидный токен + офлайн-диспетчер: бот поднялся и живой ──
    runner_mod.Bot = _GoodBot
    orig_disp = runner_mod.Dispatcher
    runner_mod.Dispatcher = _FakeDisp
    try:
        started = await RUNNER.start_tenant_bot(tid, "good:token")
        check("валидный токен -> start_tenant_bot True", started is True)
        check("бот виден живым", RUNNER.is_bot_live(tid))
        # идемпотентность: повторный вызов не плодит второй поллинг
        pair1 = RUNNER._bots[tid]
        started2 = await RUNNER.start_tenant_bot(tid, "good:token")
        check("повторный запуск идемпотентен (тот же поллинг)",
              started2 is True and RUNNER._bots[tid] is pair1)

        # ── 5) поллинг умер -> is_bot_live False -> ревайв поднимает заново ──
        old_bot, old_task = RUNNER._bots[tid]
        old_task.cancel()
        try:
            await old_task
        except asyncio.CancelledError:
            pass
        # _died-колбэк мог ещё не отработать — но is_bot_live смотрит на task.done()
        check("после смерти задачи бот считается НЕживым", not RUNNER.is_bot_live(tid))
        revived = await RUNNER.start_tenant_bot(tid, "good:token")
        check("ревайв поднял кабинет заново", revived is True and RUNNER.is_bot_live(tid))

        # ── 6) _wait_bot_live дожидается живости (использует registrar-хелпер) ──
        from app.registrar.bot import _wait_bot_live
        RUNNER._bots.pop(tid, None)
        live_now = await _wait_bot_live(tid, "good:token")
        check("_wait_bot_live поднял и подтвердил живость", live_now is True)
    finally:
        # прибираем поллинг-задачи, чтобы тест не висел
        for k in list(RUNNER._bots.keys()):
            _b, _t = RUNNER._bots.pop(k)
            _t.cancel()
        runner_mod.Dispatcher = orig_disp

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
