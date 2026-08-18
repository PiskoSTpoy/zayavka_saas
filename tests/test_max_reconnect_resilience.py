# -*- coding: utf-8 -*-
"""MAX: ЖИВОСТЬ КАНАЛА, КОРРЕКТНАЯ ОСТАНОВКА И СВЕЖЕСТЬ ВЕРСИИ (разборы 17.08).

Что здесь закреплено — и, главное, чего здесь НЕТ.

⛔ Своего retry-цикла в MaxAccount._run() быть НЕ ДОЛЖНО. Он был добавлен
17.08 и в тот же вечер откатан: свои попытки шли ПАРАЛЛЕЛЬНО внутреннему
reconnect самого pymax, при интерактивном «Войти в MAX» фоновый цикл
конкурировал за тот же номер с новым логином (боевой случай: код 264763
введён и молча потерян), а рой частых переподключений по нескольким номерам
выглядел для MAX как флуд. Переподключением занимаются два механизма, которые
уже были в проекте: внутренний reconnect pymax и внешний self-heal раз в
5 минут (_start_tenant_max). Тест 4 намеренно проверяет, что своего цикла нет.

✅ Что реально чинили и что проверяем:
  1. _run() — ОДНА попытка: упал клиент → started=False, _done выставлен,
     дальше дело self-heal, а не собственных повторов.
  2. account_live() смотрит на .started, а не на присутствие ключа в словаре.
     Раньше аккаунт, один раз попавший в self._max_workers, считался живым
     НАВСЕГДА — self-heal и уведомление владельца по нему не срабатывали
     никогда, до полного рестарта процесса.
  3. stop() не виснет на зависшем close(). Живой случай: интерактивное
     «Войти в MAX заново» провисело 60+ секунд, потому что close() у клиента
     в разгаре подключения не возвращался, а task.cancel() стоял ПОСЛЕ него.
  4. Регресс-страховка: в _run() не появился новый retry-цикл.
  5. Политика свежих версий приложения: MAX начал отбивать вход с ошибкой
     «Приложение устарело» (client.unsupported-version), а библиотека выбирает
     версию СЛУЧАЙНО и часть попыток берёт заведомо старую.

Запуск: .venv/Scripts/python.exe tests/test_max_reconnect_resilience.py"""
import asyncio, os, sys, pathlib, time, inspect
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///" + str(ROOT / "data" / "test_maxreconnect.db")
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_maxreconnect")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_maxreconnect.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, dispose
from app.engine import max_adapter as ma

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print("  [OK] " + name)
    else:
        fail += 1
        print("  [FAIL] " + name)


def make_fake_client_class(plan, hang_close=False):
    """Фабрика FakeClient с общим состоянием (счётчик вызовов start)."""
    state = {"start_calls": 0, "hold": None,
             "close_hang": asyncio.Event() if hang_close else None}

    class FakeClient:
        def __init__(self, *a, **kw):
            self._on_start_cb = None
            self.closed = False
            if state["hold"] is None:
                # Держим "живое" соединение через Event, а не sleep() — так оно
                # не зависит от возможных патчей asyncio.sleep в тесте.
                state["hold"] = asyncio.Event()

        def on_start(self):
            def deco(fn):
                self._on_start_cb = fn
                return fn
            return deco

        def on_message(self):
            return lambda fn: fn

        def on_message_edit(self):
            return lambda fn: fn

        async def start(self):
            state["start_calls"] += 1
            outcome = plan[min(state["start_calls"] - 1, len(plan) - 1)]
            if self._on_start_cb:
                await self._on_start_cb()
            if isinstance(outcome, Exception):
                raise outcome
            await state["hold"].wait()

        async def close(self):
            if state["close_hang"] is not None:
                await state["close_hang"].wait()   # никогда не установится
            self.closed = True
            if state["hold"] is not None:
                state["hold"].set()

    FakeClient._state = state
    return FakeClient


async def make_account(plan, hang_close=False):
    cls = make_fake_client_class(plan, hang_close=hang_close)
    ma.Client = cls
    acc = ma.MaxAccount(account_id=777, phone="+79990000000",
                        work_dir=str(ROOT / "data" / "_mx_test"))
    acc._test_state = cls._state
    return acc


async def main():
    await init_db()

    print("-- 1. _run(): ОДНА попытка, дальше дело self-heal --")
    acc = await make_account([Exception("[SSL: APPLICATION_DATA_AFTER_CLOSE_NOTIFY]")])
    acc._task = asyncio.create_task(acc._run())
    await asyncio.wait_for(acc._done.wait(), timeout=5)
    check("клиент стартовал РОВНО один раз (нет своего retry-цикла)",
          acc._test_state["start_calls"] == 1)
    check("started сброшен в False — движок больше не считает канал живым",
          not acc.started)
    check("_done выставлен: задача завершена, ждём self-heal", acc._done.is_set())
    check("причина обрыва сохранена", "SSL" in acc._error)

    print("\n-- 2. account_live() смотрит на .started, а не на словарь --")
    from app.engine.manager import EngineManager
    from app.models import Platform
    mgr = EngineManager()
    zombie = await make_account([Exception("обрыв")])
    zombie._task = asyncio.create_task(zombie._run())
    await asyncio.wait_for(zombie._done.wait(), timeout=5)
    mgr._max_workers[888] = zombie
    check("зомби (в словаре, но started=False) НЕ считается живым",
          mgr.account_live(888, Platform.max) is False)
    zombie.started = True
    check("реально живой — считается живым", mgr.account_live(888, Platform.max) is True)

    print("\n-- 3. stop() не виснет на зависшем close() --")
    # Боевой случай: «Войти в MAX заново» висел 60+ секунд, потому что close()
    # у клиента в разгаре подключения не возвращался, а cancel() был ПОСЛЕ него.
    acc3 = await make_account(["ok"], hang_close=True)
    acc3._task = asyncio.create_task(acc3._run())
    for _ in range(80):
        await asyncio.sleep(0.01)
        if acc3.started:
            break
    check("клиент поднялся (готов к проверке зависшего close)", acc3.started)
    t0 = time.monotonic()
    await asyncio.wait_for(acc3.stop(), timeout=9)
    elapsed = time.monotonic() - t0
    check("stop() вернулся за %.1fс — таймаут close() сработал, а не повис "
          "на десятки секунд, как в бою" % elapsed, elapsed < 7)
    check("задача остановлена, несмотря на зависший close()", acc3._task.done())
    check("started сброшен", not acc3.started)

    print("\n-- 4. Регресс: свой retry-цикл в _run() НЕ вернулся --")
    src = inspect.getsource(ma.MaxAccount._run)
    check("в _run() нет цикла повторных попыток (while)", "while " not in src)
    check("в _run() нет собственной паузы между попытками", "asyncio.sleep" not in src)
    check("остался пояснительный комментарий, почему цикла быть не должно",
          "self-heal" in src or "НЕ ДЕЛАТЬ" in src)

    print("\n-- 5. Политика свежих версий приложения MAX --")
    from pymax import config as pcfg
    builds = [b for _, b in pcfg.PREFERRED_VERSION]
    all_builds = [b for _, b in pcfg.APP_VERSIONS]
    check("разрешены только свежие сборки (самые старые из списка отсеяны)",
          min(builds) > min(all_builds))
    check("LEGACY_VERSIONS не содержит устаревших — иначе часть входов "
          "гарантированно отлетала бы с «Приложение устарело»",
          min(b for _, b in pcfg.LEGACY_VERSIONS) == min(builds))
    ua = pcfg.ExtraConfig().generate_user_agent()
    check("сгенерированный user-agent несёт свежую сборку",
          ua.build_number >= min(builds))

    await dispose()
    print("\nИТОГ: OK=%d FAIL=%d" % (ok, fail))
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
