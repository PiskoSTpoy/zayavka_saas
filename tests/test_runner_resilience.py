# -*- coding: utf-8 -*-
"""УСТОЙЧИВОСТЬ ЗАПУСКА КАБИНЕТА К ОБРЫВУ СЕТИ.

Реальный сбой 01.08: интернет моргнул, `bot.get_me()` при старте упал с
ClientConnectorError — и код счёл токен битым: «кабинет не поднят». Бот пролежал,
пока человек не написал «всё бот лег». Сеть вернулась через минуту, но кабинет
уже не поднимался — его просто не запустили.

Контракт: НЕ стартуем только при ЯВНОМ отказе авторизации (токен отозван).
Любая сетевая ошибка → стартуем, polling переподключится сам.

Запуск: .venv/Scripts/python.exe tests/test_runner_resilience.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_runres.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_runres")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_p = ROOT / "data" / "test_runres.db"
if _p.exists():
    _p.unlink()

from app.db import init_db, get_session
from app import repo

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class FakeSession:
    async def close(self): pass


class FakeBot:
    """Бот, который на get_me() бросает заданную ошибку."""
    def __init__(self, token, default=None, err=None):
        self.token = token; self._err = err; self.session = FakeSession()
        self.id = 1
    async def get_me(self):
        if self._err:
            raise self._err
        class Me: username = "test_bot"; id = 1
        return Me()
    async def delete_webhook(self, **kw): return True


class FakeDispatcher:
    started = []
    def __init__(self, *a, **kw): self._data = {}
    def __setitem__(self, k, v): self._data[k] = v
    def include_router(self, r): pass
    def update(self, *a, **kw): pass
    @property
    def message(self): return self
    @property
    def callback_query(self): return self
    def outer_middleware(self, fn=None):
        def deco(f): return f
        return deco if fn is None else fn
    def middleware(self, fn=None):
        def deco(f): return f
        return deco if fn is None else fn
    async def start_polling(self, bot, **kw):
        FakeDispatcher.started.append(bot.token)
        await asyncio.sleep(0.05)


async def main():
    await init_db()
    from app.tenant import runner as R
    from aiogram.exceptions import TelegramUnauthorizedError

    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=100, company_name="СпецТех")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_client_bot(s, tid, "123:FAKE", "test_bot")

    orig_bot, orig_dp = R.Bot, R.Dispatcher
    R.Dispatcher = FakeDispatcher

    async def run_with(err):
        FakeDispatcher.started.clear()
        R.Bot = lambda token, default=None: FakeBot(token, default, err)
        runner = R.TenantRunner()
        res = await runner.start_tenant_bot(tid, "123:FAKE")
        await asyncio.sleep(0.15)
        try:
            await runner.shutdown()
        except Exception:
            pass
        return res, list(FakeDispatcher.started)

    # 1) СЕТЬ ЛЕЖИТ — кабинет обязан подняться
    net_err = OSError("[WinError 121] Превышен таймаут семафора")
    res, started = await run_with(net_err)
    check("при сетевой ошибке кабинет ВСЁ РАВНО поднят", res is True)
    check("polling запущен, несмотря на обрыв", bool(started))

    # 2) второй вид сетевой ошибки (соединение сброшено)
    res, started = await run_with(ConnectionResetError("Указанное сетевое имя более недоступно"))
    check("обрыв соединения тоже не мешает старту", res is True and bool(started))

    # 3) ТОКЕН ОТОЗВАН — стартовать НЕЛЬЗЯ
    unauth = TelegramUnauthorizedError(method=None, message="Unauthorized")
    res, started = await run_with(unauth)
    check("при отозванном токене кабинет НЕ поднимается", res is False)
    check("polling при отозванном токене не запускался", not started)

    # 4) всё хорошо — обычный старт
    res, started = await run_with(None)
    check("исправный токен: кабинет поднят", res is True and bool(started))

    R.Bot, R.Dispatcher = orig_bot, orig_dp
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
