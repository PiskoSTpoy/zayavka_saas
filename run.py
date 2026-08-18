# -*- coding: utf-8 -*-
"""
Точка входа SaaS-форвардера.

Поднимает в одном процессе:
  • главный (регистрационный) бот — приём клиентов, оплата, создание кабинетов;
  • всех клиентских ботов, у кого уже есть кабинет (после рестарта).

Движок рассылки (listener MAX/TG + senders) подключается сюда же на следующем
шаге интеграции (Фаза 1→2).

Запуск:  .venv/Scripts/python.exe run.py
"""
from __future__ import annotations

import asyncio
import logging
import os
import time

from app import config
from app.db import init_db, dispose
from app.registrar.bot import build_dispatcher
from app.tenant.runner import RUNNER

# Путь от корня проекта, а не от cwd: иначе запуск из другой папки создавал бы
# ВТОРОЙ lock-файл и второй экземпляр движка (двойная рассылка + конфликт поллинга).
_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
_LOCK = os.path.join(_PROJECT_ROOT, "data", "forwarder.lock")


def _heartbeat_fresh(max_age_sec: int = 180) -> bool:
    """Свежий ли пульс движка. Живой форвардер обновляет его каждые 30 секунд."""
    try:
        path = os.path.join(_PROJECT_ROOT, "data", "heartbeat.txt")
        with open(path, encoding="utf-8") as f:
            return (time.time() - int((f.read() or "0").strip())) < max_age_sec
    except Exception:
        return False


def _process_exe(pid: int) -> str | None:
    """Путь к exe процесса через Windows API. None — узнать не удалось."""
    if os.name != "nt" or pid <= 0:
        return None
    try:
        import ctypes
        from ctypes import wintypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return ""            # процесса нет — не «не смогли», а «пусто»
        try:
            size = wintypes.DWORD(32768)
            buf = ctypes.create_unicode_buffer(size.value)
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return buf.value
            return ""
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


def _same_service(pid: int) -> bool:
    """Это ДЕЙСТВИТЕЛЬНО наш процесс, а не чужой с переиспользованным PID?

    После жёсткого убийства (kill -9 / выключение питания) lock-файл остаётся, и
    Windows со временем выдаёт тот же PID другой программе — тогда форвардер уже
    никогда не стартовал бы («уже запущен»).

    Проверяли через wmic, но в Windows 11 его больше нет (команда просто не
    находится), а psutil в окружении не установлен — обе ветки падали, и функция
    всегда отвечала «да, наш». То есть защита от протухшего lock не работала.
    Теперь спрашиваем PowerShell, а если и он недоступен — смотрим на пульс.
    """
    exe = _process_exe(pid)
    if exe is not None:
        # Имя исполняемого файла берём у самой Windows — без wmic, PowerShell и
        # сторонних пакетов, которых в окружении может не быть.
        if "python" not in exe.lower():
            return False          # PID занят чужой программой — lock протух
        return True               # наш python (возможно, подвисший) — второй не нужен
    try:
        import psutil  # type: ignore
        return "run.py" in " ".join(psutil.Process(pid).cmdline()).lower()
    except Exception:
        pass
    # Последний рубеж: живой форвардер обновляет пульс. Протух — значит это чужой
    # процесс занял наш PID, и блокировать запуск из-за него нельзя.
    return _heartbeat_fresh()


def _pid_alive(pid: int) -> bool:
    """Жив ли процесс с таким PID (Windows через OpenProcess, иначе os.kill(0))."""
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED
            if h:
                ctypes.windll.kernel32.CloseHandle(h)
                return True
            return False
        os.kill(pid, 0)
        return True
    except Exception:
        return False


_STOP_FLAG = os.path.join(_PROJECT_ROOT, "data", "stop.flag")


async def _watch_stop_flag(on_stop, flag_path: str = _STOP_FLAG) -> None:
    """Опрашивает flag_path (по умолчанию data/stop.flag) раз в секунду — способ
    попросить процесс выйти ШТАТНО (дойти до ENGINE.shutdown()/RUNNER.shutdown(),
    закрыть pymax/Baileys клиентов чисто) вместо Stop-Process -Force снаружи.

    До этого единственный способ перезапустить движок для деплоя — прибить PID
    жёстко (TerminateProcess), а Windows не даёт консольному процессу без
    прикреплённой консоли послать мягкий CTRL_C/CTRL_BREAK со стороны. Жёсткий
    килл может оборвать pymax ровно в момент записи session.db на диск — реальный
    инцидент 04.08: MAX-аккаунт с рабочей сессией (17 групп) превратился в
    4-байтовый битый файл ("file is not a database"), пришлось заново
    авторизовываться. Флаг-файл даёт внешнему деплою (агенту/скрипту) попросить
    процесс закрыться самому и дождаться реального выхода, не убивая его.

    flag_path параметризован НЕ просто так: тест этой функции по умолчанию бил
    бы по РЕАЛЬНОМУ data/stop.flag — том же файле, что слушает боевой процесс
    (если он запущен с уже задеплоенным кодом). Гонка теста с боевым вотчером
    один раз уже поймана здесь же (flaky-таймаут в прогоне 04.08): тест успевал
    создать флаг, а боевой процесс подхватывал и удалял его первым — тест не
    дожидался срабатывания, а хуже того, боевой бот реально уходил в остановку
    как побочный эффект прогона тестов."""
    log = logging.getLogger("main")
    while True:
        try:
            await asyncio.sleep(1)
            found = os.path.exists(flag_path)
        except asyncio.CancelledError:
            raise
        except Exception:
            found = False   # временный сбой опроса ФС — пробуем на следующем цикле
        if not found:
            continue
        # Флаг УЖЕ потреблён (снят с диска) до вызова on_stop — при ошибке в
        # on_stop watcher обязан выйти, а не тихо крутиться дальше и делать вид,
        # что запрос на остановку ещё «в очереди» (деплой ждал бы вечно).
        try:
            os.remove(flag_path)
        except Exception:
            pass
        log.info("%s — штатная остановка по запросу деплоя", flag_path)
        try:
            result = on_stop()
            if asyncio.iscoroutine(result):
                await result
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.error("%s: on_stop() упал (%s) — процесс НЕ остановлен "
                      "штатно, потребуется Stop-Process", flag_path, e)
        return


def _acquire_single_instance() -> bool:
    """True — мы единственный экземпляр. Не даём автозапуску и ручному запуску
    столкнуться (два бота на одном токене → конфликт поллинга)."""
    try:
        os.makedirs("data", exist_ok=True)
        if os.path.exists(_LOCK):
            try:
                old = int((open(_LOCK, encoding="utf-8").read() or "0").strip())
            except Exception:
                old = 0
            if old and old != os.getpid() and _pid_alive(old) and _same_service(old):
                return False
        with open(_LOCK, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass  # блокировка не критична — при сбое просто продолжаем
    return True


async def main():
    logging.basicConfig(
        level=getattr(logging, config.LOG_LEVEL, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log = logging.getLogger("main")

    if not _acquire_single_instance():
        log.error("Форвардер уже запущен (data/forwarder.lock). Второй экземпляр не стартую.")
        return

    # Пульс — СРАЗУ. Пока его писал только фоновый цикл движка (и то после первой
    # 30-секундной паузы), сторож видел старую метку от прошлого запуска и мог убить
    # только что стартовавший процесс: получался флап-перезапуск после каждой
    # перезагрузки ПК, а заявки в это окно терялись.
    try:
        from app.engine.manager import write_heartbeat
        write_heartbeat()
    except Exception as e:
        log.warning("не удалось отметить пульс при старте: %s", e)

    miss = config.missing_required(for_full_run=True)
    if miss:
        log.error("Не заполнены обязательные настройки:\n  - %s", "\n  - ".join(miss))
        return

    # Без списка админов админ-операции главного бота НЕДОСТУПНЫ никому (это
    # безопасно, но легко принять за поломку). Раньше пустой список означал
    # «админ — любой», что позволяло постороннему выдать себе подписку.
    if not config.ADMIN_TG_IDS:
        log.warning("ADMIN_TG_IDS пуст — ручная активация подписки недоступна. "
                    "Узнайте свой id командой /myid у главного бота и впишите в .env")

    if config.OPEN_ACCESS:
        log.warning("=" * 70)
        log.warning("⚠️  OPEN_ACCESS=1: ТЕСТОВЫЙ РЕЖИМ — доступ ко ВСЕМ ботам открыт "
                    "ЛЮБОМУ пользователю (кабинеты без проверки владельца, админ — "
                    "каждый). Перед боевой эксплуатацией убери OPEN_ACCESS из .env!")
        log.warning("=" * 70)

    await init_db()

    # 1) поднять всех уже созданных клиентских ботов
    await RUNNER.start_all()

    # 2) поднять движок рассылки для всех тенантов с активными аккаунтами
    from app.engine.manager import ENGINE
    from app import repo
    from app.db import get_session
    # Пульс и учёт активности крутятся всегда, даже если ни один тенант не поднялся:
    # иначе сторож принимает живой процесс за зависший и убивает его по кругу.
    ENGINE.ensure_background()
    # all_active_tenants, а НЕ all_tenants_with_bot: воркеры рассылки нужны
    # конторе независимо от того, есть ли у неё СОБСТВЕННЫЙ кабинет-бот. По
    # старой выборке контора, живущая в едином боте, не подняла бы ни одного
    # воркера — то есть просто не рассылала бы заявки. Легаси-конторы проходят
    # по обеим выборкам, для них ничего не меняется.
    async with get_session() as s:
        tenants = await repo.all_active_tenants(s)

    async def _start_engines():
        """Поднять воркеры рассылки ФОНОМ, не задерживая запуск ботов.

        Разбор 17.08 вечером (жалоба «бот не работает» сразу после рестарта):
        раньше этот цикл стоял ПРЯМО здесь и блокировал всё, что ниже, —
        включая запуск главного бота (шаг 3). Один только MAX способен
        занять минуты: start_tenant ждёт start_existing каждого аккаунта, а
        тот при обрыве уходит в паузы ретрая (30с-5мин). По логу 18:15:48 →
        клиентские боты поднялись за 30 секунд, а ГЛАВНЫЙ — только в
        18:21:28: почти шесть минут человек писал боту и не получал ответа,
        хотя процесс был жив и здоров.

        Рассылка от фонового подъёма не страдает: заявка, пришедшая до того
        как воркеры встали, всё равно обслуживается — handle_request берёт
        воркеры из реестра в момент отправки, а не на старте."""
        for t in tenants:
            try:
                n = await ENGINE.start_tenant(t.id)
                if n:
                    log.info("Движок тенанта %s: %d воркер(ов)", t.id, n)
            except Exception as e:
                log.warning("Движок тенанта %s не поднялся: %s", t.id, e)

    _engines_task = asyncio.create_task(_start_engines())

    # 3) запустить главный бот — ТОЛЬКО если он вообще заведён.
    # Базовый сценарий: одна контора = один бот-кабинет, витрина не нужна. Тогда
    # процесс просто держит кабинеты и движок рассылки и живёт дальше.
    if not config.REGISTRAR_BOT_TOKEN:
        log.info("Главный бот не настроен (REGISTRAR_BOT_TOKEN пуст) — работаем без "
                 "витрины. Кабинетов активно: %d", len(RUNNER._bots))
        _stop_evt = asyncio.Event()
        watcher = asyncio.create_task(_watch_stop_flag(_stop_evt.set))
        try:
            await _stop_evt.wait()
        except (KeyboardInterrupt, SystemExit, asyncio.CancelledError):
            pass
        finally:
            watcher.cancel()
            _engines_task.cancel()   # мог ещё поднимать воркеры — не держим выход
            await ENGINE.shutdown()
            await RUNNER.shutdown()
            await dispose()
            try:
                if os.path.exists(_LOCK) and int(open(_LOCK).read().strip() or 0) == os.getpid():
                    os.remove(_LOCK)
            except Exception:
                pass
        return

    bot, dp = build_dispatcher()
    # Отдаём живой объект бота движку: суточный дайджест лидов пишет владельцу
    # ПЕРВЫМ, вне ответа на его сообщение, и без ссылки на Bot это невозможно.
    try:
        from app.registrar.bot import set_main_bot
        set_main_bot(bot)
    except Exception as e:
        log.warning("не удалось передать главного бота движку: %s", e)
    # Имя главного бота нужно клиентским кабинетам: посторонним они отвечают
    # «это чужой кабинет, свой подключайте у @главного_бота».
    try:
        from app.tenant import runner as _runner_mod
        _me = await bot.get_me()
        _runner_mod.MAIN_BOT_USERNAME = _me.username or ""
    except Exception as e:
        log.warning("не удалось узнать имя главного бота: %s", e)
    # Платёж мог пройти ровно в момент рестарта — дослеживаем такие, иначе клиент
    # заплатил, а подписка не включилась.
    try:
        from app.registrar.bot import resume_pending_payments
        await resume_pending_payments(bot)
    except Exception as e:
        log.warning("не удалось возобновить слежение за платежами: %s", e)
    log.info("Главный бот запущен. Клиентских ботов активно: %d", len(RUNNER._bots))
    watcher = asyncio.create_task(_watch_stop_flag(dp.stop_polling))
    try:
        # Обрыв интернета (WinError 64/121) раньше валил start_polling наружу и
        # УБИВАЛ ВЕСЬ ПРОЦЕСС вместе с движком: заявка в середине рассылки терялась,
        # спасал только сторож через минуту. Теперь polling перезапускаем сами с
        # backoff, а движок/клиентские боты продолжают жить и дорассылать.
        import time as _time
        backoff = 5
        while True:
            started_at = _time.monotonic()
            try:
                await dp.start_polling(bot, handle_signals=False)
                break  # штатная остановка (stop_polling)
            except (KeyboardInterrupt, SystemExit, asyncio.CancelledError):
                raise
            except Exception as e:
                if _time.monotonic() - started_at > 600:
                    backoff = 5  # долго жил — сбой свежий, не копим задержку
                log.error("polling главного бота упал: %s — перезапуск через %dс "
                          "(движок рассылки продолжает работать)", e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300)
    finally:
        watcher.cancel()
        _engines_task.cancel()   # мог ещё поднимать воркеры — не держим выход
        await ENGINE.shutdown()
        await RUNNER.shutdown()
        await bot.session.close()
        await dispose()
        try:
            if os.path.exists(_LOCK) and int(open(_LOCK).read().strip() or 0) == os.getpid():
                os.remove(_LOCK)
        except Exception:
            pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
