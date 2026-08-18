# -*- coding: utf-8 -*-
"""
WhatsApp-адаптер (Python-сторона). Управляет Node-воркером (app/engine/wa_worker)
как подпроцессом и общается с ним по локальному HTTP.

Логин WhatsApp — по КОДУ ПРИВЯЗКИ: воркер генерит 8-значный код, мы показываем
его клиенту, клиент вводит в приложении (Связанные устройства → Привязать по
номеру телефона). Затем опрашиваем /status до connected.

Один Node-процесс обслуживает все WhatsApp-аккаунты всех тенантов (по account_id),
у каждого своя папка авторизации.
"""
from __future__ import annotations

import asyncio
import logging
import os

import aiohttp

from app import config

log = logging.getLogger("wa_adapter")


def _resolve_node() -> str:
    """Найти node.exe НАДЁЖНО.

    Реальный сбой: после перезагрузки автозапуск стартует до того, как PATH
    пользователя подхвачен, `node` не находится — и WhatsApp молча не работает
    до ручного вмешательства. Поэтому ищем в PATH, а затем в типовых папках.
    """
    import shutil
    cand = (config.NODE_BIN or "node").strip()
    if os.path.isabs(cand) and os.path.exists(cand):
        return cand
    found = shutil.which(cand) or shutil.which("node")
    if found:
        return found
    for p in (
        r"C:\Program Files\nodejs\node.exe",
        r"C:\Program Files (x86)\nodejs\node.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\nodejs\node.exe"),
        os.path.expandvars(r"%ProgramFiles%\nodejs\node.exe"),
        "/usr/bin/node", "/usr/local/bin/node",
    ):
        if p and os.path.exists(p):
            return p
    return ""

_BASE = f"http://127.0.0.1:{config.WA_WORKER_PORT}"
_WORKER_DIR = os.path.join(os.path.dirname(__file__), "wa_worker")


def _worker_code_version() -> str:
    """Отпечаток worker.js на диске — тот же способ, что воркер считает про себя
    (sha1 файла, первые 12 символов). Расхождение означает «в памяти крутится код
    до выкатки»: воркер теперь переживает перезапуск Python, и без этой сверки
    обновление worker.js молча не применялось бы до ручного убийства процесса.
    Пустая строка при ошибке чтения — тогда сверка просто не выполняется и мы
    оставляем живой воркер в покое (лучше старый код, чем разрыв всех сессий)."""
    try:
        import hashlib
        with open(os.path.join(_WORKER_DIR, "worker.js"), "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()[:12]
    except Exception:
        return ""


class _WorkerProcess:
    """Синглтон Node-воркера: запускает процесс и держит HTTP-сессию."""

    def __init__(self):
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._log_fh = None
        # Человекочитаемая причина последнего отказа — её показываем клиенту, чтобы
        # он (и я) не гонялись за ложным «нет Node.js», когда дело в занятом порту.
        self.last_error: str = ""

    def _log_tail(self, n: int = 12) -> str:
        try:
            log_path = os.path.join(str(config.DATA_DIR), "wa_worker.log")
            with open(log_path, encoding="utf-8", errors="replace") as f:
                return "".join(f.readlines()[-n:])
        except Exception:
            return ""

    async def ensure(self) -> bool:
        async with self._lock:
            self.last_error = ""
            # Воркер ПЕРЕЖИВАЕТ перезапуск Python (см. manager.shutdown): живые
            # WhatsApp-сессии не должны рваться из-за того, что мы обновили движок.
            # Поэтому здесь может отозваться процесс, запущенный ПРОШЛЫМ экземпляром
            # Python — это штатно, переиспользуем его. Но если worker.js с тех пор
            # изменился, в памяти крутится СТАРЫЙ код и выкатка молча не применилась
            # бы: сверяем отпечаток и в этом случае просим уйти и поднимаем новый.
            health = await self._health()
            if health is not None:
                running = str(health.get("code_version") or "")
                mine = _worker_code_version()
                if running and mine and running != mine:
                    log.info("WA-воркер работает на устаревшем коде (%s, ожидаю %s) — "
                             "перезапускаю, чтобы применить обновление", running, mine)
                    await self._shutdown_running()
                else:
                    return True
            # Две попытки: вторая — только если первую заблокировал ЗАВИСШИЙ воркер,
            # державший порт. Он не отвечает на /health (переиспользовать нельзя) и не
            # примет /shutdown, а поскольку воркер больше не дочерний, terminate() по
            # нему тоже недоступен — снимаем принудительно и стартуем заново.
            for attempt in (1, 2):
                if self._proc and self._proc.returncode is None:
                    # процесс жив, но /health ещё не отвечает — подождём
                    pass
                else:
                    env = dict(os.environ)
                    env["WA_WORKER_PORT"] = str(config.WA_WORKER_PORT)
                    env["WA_DATA_DIR"] = config.WA_DATA_DIR
                    os.makedirs(config.WA_DATA_DIR, exist_ok=True)
                    # логи воркера — в файл, чтобы диагностировать привязку/подключение
                    log_path = os.path.join(str(config.DATA_DIR), "wa_worker.log")
                    node_bin = _resolve_node()
                    if not node_bin:
                        self.last_error = ("Node.js не найден. Установите Node.js или "
                                           "пропишите NODE_BIN=<путь> в .env")
                        log.error(self.last_error)
                        return False
                    try:
                        self._log_fh = open(log_path, "a", encoding="utf-8")
                        # ПОЛНЫЙ путь к worker.js (а не просто «worker.js»): на машине
                        # может крутиться второй продукт со своим воркером, и сторож
                        # должен по командной строке отличать СВОЙ node от чужого.
                        # Иначе перезапуск одного продукта убивает WhatsApp другого.
                        self._proc = await self._spawn_detached(
                            node_bin, os.path.join(_WORKER_DIR, "worker.js"), env)
                        log.info("WA Node-воркер запущен (pid=%s, node=%s), лог: %s",
                                 self._proc.pid, node_bin, log_path)
                    except FileNotFoundError:
                        self.last_error = f"не удалось запустить node ({node_bin})"
                        log.error(self.last_error)
                        return False
                # ждём готовности /health; но если node СРАЗУ упал (типичное — занятый
                # порт), не ждём 15с впустую, а читаем лог и называем причину точно.
                retry_after_kill = False
                for _ in range(30):
                    if await self._alive():
                        return True
                    if self._proc and self._proc.returncode is not None:
                        tail = self._log_tail()
                        port = config.WA_WORKER_PORT
                        if "EADDRINUSE" in tail and attempt == 1 \
                                and await self._kill_stale_worker():
                            log.warning("порт %s держал зависший WhatsApp-воркер — снял "
                                        "принудительно, поднимаю заново", port)
                            self._proc = None
                            retry_after_kill = True
                            break
                        if "EADDRINUSE" in tail:
                            self.last_error = (
                                f"порт {port} занят другим процессом — WhatsApp-воркер не "
                                f"смог подняться. Освободите порт {port} и повторите.")
                        else:
                            self.last_error = ("WhatsApp-воркер завершился при старте "
                                               "(см. data/wa_worker.log)")
                        log.error("%s | лог: %s", self.last_error, tail.strip()[-300:])
                        return False
                    await asyncio.sleep(0.5)
                if not retry_after_kill:
                    break
            self.last_error = "WhatsApp-воркер не поднялся за 15с (см. data/wa_worker.log)"
            log.error(self.last_error)
            return False

    async def _alive(self) -> bool:
        return await self._health() is not None

    async def _health(self) -> dict | None:
        """Ответ /health живого воркера или None, если он не отвечает. Отдельно от
        _alive(), потому что нужен не только факт «жив», но и версия кода в нём."""
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(f"{_BASE}/health", timeout=aiohttp.ClientTimeout(total=2)) as r:
                    if r.status != 200:
                        return None
                    return await r.json()
        except Exception:
            return None

    async def _spawn_detached(self, node_bin: str, script: str, env: dict):
        """Запустить воркер ОТВЯЗАННЫМ от жизни Python-процесса.

        Замер 07.08 показал: одного лишь отказа от WORKER.stop() мало — воркер всё
        равно умирал вместе с движком (в логе воркера НЕТ нашей записи о команде
        завершения, то есть его снимала система). Причина — наследование: без
        отдельной группы процесс получает сигналы консоли родителя, а если Python
        запущен внутри Job Object, ребёнок попадает в тот же job и убивается вместе
        с ним. Поэтому на Windows просим отдельную группу, отсутствие консоли и
        выход из job. CREATE_BREAKAWAY_FROM_JOB не разрешён, если job запрещает
        breakaway, — тогда молча повторяем без него (это не смертельно: часть
        сценариев всё равно выиграет от DETACHED_PROCESS).

        На POSIX достаточно start_new_session=True (собственная сессия и группа —
        процесс перестаёт получать SIGHUP/SIGINT родителя)."""
        common = dict(cwd=_WORKER_DIR, env=env,
                      stdout=self._log_fh, stderr=self._log_fh,
                      stdin=asyncio.subprocess.DEVNULL)
        if os.name != "nt":
            return await asyncio.create_subprocess_exec(
                node_bin, script, start_new_session=True, **common)
        import subprocess as _sp
        base = _sp.DETACHED_PROCESS | _sp.CREATE_NEW_PROCESS_GROUP
        breakaway = getattr(_sp, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        try:
            return await asyncio.create_subprocess_exec(
                node_bin, script, creationflags=base | breakaway, **common)
        except FileNotFoundError:
            # node не найден — повтор бессмысленен, причина не во флагах.
            raise
        except OSError as e:
            log.info("выход из job-объекта недоступен (%s) — запускаю воркер без него", e)
            return await asyncio.create_subprocess_exec(
                node_bin, script, creationflags=base, **common)

    async def _kill_stale_worker(self) -> bool:
        """Принудительно снять node-процесс ЭТОГО проекта, зависший на нашем порту.

        Фильтр по полному пути к своему worker.js — на машине работает второй продукт
        с точно таким же именем файла, и убийство «всех node» погасило бы его боевой
        WhatsApp. Возвращает True, если процесс был найден и снят."""
        target = os.path.join(_WORKER_DIR, "worker.js")
        try:
            if os.name == "nt":
                ps = (
                    "$t = @'\n" + target + "\n'@; "
                    "$p = Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | "
                    "Where-Object { $_.CommandLine -and $_.CommandLine.Contains($t) }; "
                    "if ($p) { $p | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }; "
                    "'KILLED' } else { 'NONE' }"
                )
                proc = await asyncio.create_subprocess_exec(
                    "powershell", "-NoProfile", "-NonInteractive", "-Command", ps,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            else:
                proc = await asyncio.create_subprocess_exec(
                    "pkill", "-f", target,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
        except Exception as e:
            log.warning("не удалось снять зависший WhatsApp-воркер: %s", e)
            return False
        killed = (b"KILLED" in (out or b"")) if os.name == "nt" else (proc.returncode == 0)
        if not killed:
            return False
        # Порт освобождается не мгновенно — дожидаемся, иначе повторный запуск
        # упрётся в тот же EADDRINUSE и мы решим, что лечение не сработало.
        for _ in range(20):
            if await self._health() is None:
                break
            await asyncio.sleep(0.25)
        await asyncio.sleep(0.5)
        return True

    async def _shutdown_running(self) -> None:
        """Попросить УЖЕ РАБОТАЮЩИЙ воркер завершиться и дождаться его смерти.

        terminate() тут не годится: после перезапуска Python процесс воркера нам не
        дочерний, self._proc = None, и убивать нечего. Поэтому просим по HTTP."""
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post(f"{_BASE}/shutdown",
                                  timeout=aiohttp.ClientTimeout(total=5)):
                    pass
        except Exception as e:
            log.warning("WA-воркер не принял команду завершения: %s", e)
        # Ждём, пока порт реально освободится, иначе новый процесс упадёт с EADDRINUSE.
        for _ in range(20):
            if await self._health() is None:
                break
            await asyncio.sleep(0.25)
        self._proc = None   # прежний объект процесса больше не описывает реальность

    async def post(self, path: str, payload: dict) -> dict | None:
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post(f"{_BASE}{path}", json=payload,
                                  timeout=aiohttp.ClientTimeout(total=30)) as r:
                    return await r.json()
        except Exception as e:
            log.warning("WA post %s err: %s", path, e)
            return None

    async def get(self, path: str, params: dict) -> dict | None:
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(f"{_BASE}{path}", params=params,
                                 timeout=aiohttp.ClientTimeout(total=30)) as r:
                    return await r.json()
        except Exception as e:
            log.warning("WA get %s err: %s", path, e)
            return None

    async def stop(self):
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.terminate()
            except Exception:
                pass


WORKER = _WorkerProcess()


# ------------------------------ логин из бота --------------------------------
async def begin_login(account_id: int, phone: str, pair: bool = False,
                      mode: str = "code") -> dict:
    """Поднять WhatsApp-аккаунт. pair=True — ЯВНАЯ привязка (пользователь нажал
    «Подключить WhatsApp», можно запрашивать код). pair=False — только восстановить
    сессию при старте движка/самолечении: код НЕ запрашивается, иначе клиенту летят
    бесконечные пуши «введите код» на незалогинившийся номер.

    mode="qr" — привязка ПО QR-КОДУ (второй, более надёжный путь: регистрация по
    8-значному коду у WhatsApp периодически отдаёт 405 Connection Failure, а QR в
    тот же момент выдаётся штатно). Возвращает {code, qr, connected, registered}
    либо {error}."""
    if not await WORKER.ensure():
        return {"error": WORKER.last_error or "WhatsApp-воркер недоступен"}
    res = await WORKER.post("/start", {
        "account_id": str(account_id), "phone": phone, "pair": bool(pair),
        "mode": "qr" if mode == "qr" else "code"})
    if res is None:
        return {"error": "воркер не ответил"}
    return res


async def get_qr(account_id: int) -> str:
    """Свежая строка QR (WhatsApp перевыпускает её каждые ~20с). Пусто — QR больше
    не нужен: либо уже подключились, либо привязка сорвалась."""
    st = await WORKER.get("/status", {"account_id": str(account_id)})
    return (st or {}).get("qr") or ""


async def unlink(account_id: int) -> dict:
    """ПО-НАСТОЯЩЕМУ отвязать устройство от WhatsApp: воркер шлёт серверу
    remove-companion-device (sock.logout) и стирает локальную сессию.

    Зачем отдельно от stop(): stop() глушит только НАШ процесс, а привязанное
    устройство «Google Chrome (Ubuntu)» остаётся в списке на телефоне владельца
    навсегда. У WhatsApp лимит привязанных устройств (обычно 4). Призраки от
    удалённых и перенесённых аккаунтов его выедали, WhatsApp начинал вышибать
    ЖИВЫЕ сессии (401 loggedOut), код просил переподвязку, каждая переподвязка —
    новое устройство и полная синхронизация, то есть пуш «Синхронизация с
    WhatsApp Business ... завершена» владельцу. Разбор 06.08: за историю набежало
    19 привязок на 2-3 номера, из них у одного аккаунта 11 — отсюда и спам.

    Возвращает {ok, logged_out}. logged_out=False означает, что на сервере отвязать
    не вышло (сокет был уже мёртв) — локально почищено, но устройство останется
    в списке на телефоне и его нужно снять руками."""
    if not await WORKER.ensure():
        return {"ok": False, "logged_out": False,
                "error": WORKER.last_error or "WhatsApp-воркер недоступен"}
    res = await WORKER.post("/unlink", {"account_id": str(account_id)})
    if res is None:
        return {"ok": False, "logged_out": False, "error": "воркер не ответил"}
    return res


async def poll_connected(account_id: int, timeout: float = 120, interval: float = 3) -> bool:
    """Опрашивать статус, пока не подключится (клиент ввёл код) или не выйдет таймаут."""
    steps = int(timeout / interval)
    for _ in range(steps):
        st = await WORKER.get("/status", {"account_id": str(account_id)})
        if st and st.get("connected"):
            return True
        await asyncio.sleep(interval)
    return False


# ------------------------- воркер для менеджера -------------------------------
class WaAccount:
    """Хэндл WhatsApp-аккаунта для движка (интерфейс broadcast/list_groups)."""

    def __init__(self, account_id: int):
        self.account_id = account_id
        self.started = True  # менеджер проверяет .started

    async def broadcast(self, text: str, group_ids: list[str], delay=(5, 15)) -> dict:
        """Отдать пачку воркеру. Воркер шлёт в фоне, поэтому «ok» здесь = ПРИНЯТО В
        РАБОТУ, а не доставлено. Но отказ самого воркера (офлайн/ошибка HTTP) обязан
        считаться неудачей: раньше при `{"error": "whatsapp offline"}` рассылка
        рапортовала успех и клиент видел «разослано», хотя не ушло ничего."""
        # delay_min_ms/max_ms — РАНЬШЕ не передавались вовсе: воркер шёл со своим
        # фиксированным темпом (5-15с), независимо от настроенной в кабинете
        # пачки. «Быстро внутри пачки (1-3с), пауза между пачками» для WhatsApp
        # попросту не работало — только для Telegram/MAX, где delay применяется
        # честно (разбор 15.08).
        res = await WORKER.post("/send", {
            "account_id": str(self.account_id), "text": text, "group_ids": group_ids,
            "delay_min_ms": int(delay[0] * 1000), "delay_max_ms": int(delay[1] * 1000),
        })
        if not res or res.get("error") or not res.get("accepted", True):
            reason = (res or {}).get("error", "воркер не ответил")
            log.warning("WA acc=%s рассылка НЕ принята: %s", self.account_id, reason)
            # failed НЕ заполняем: виноват аккаунт/воркер, а не группы — иначе
            # счётчик неудач отключил бы живые чаты.
            return {"ok": 0, "error": len(group_ids), "total": len(group_ids),
                    "failed": [], "account_error": str(reason)}

        batch_id = res.get("batch_id")
        if not batch_id:
            # старый воркер без /send_status — считаем принятым, отметить нечего
            return {"ok": res.get("total", 0), "error": 0,
                    "total": res.get("total", len(group_ids)), "failed": []}

        # Дожидаемся РЕАЛЬНОГО результата: воркер шлёт с паузами 5-15с на группу.
        # Без этого недоставленные группы были не видны и мёртвые WhatsApp-чаты
        # никогда не отключались (счётчик неудач не срабатывал).
        budget = 60 + len(group_ids) * 20          # запас на паузы воркера
        waited = 0.0
        while waited < budget:
            await asyncio.sleep(5)
            waited += 5
            st = await WORKER.get("/send_status", {"batch_id": batch_id})
            if not st or st.get("error") == "unknown batch":
                break
            if st.get("done"):
                failed = [str(x) for x in (st.get("failed") or [])]
                # sent_refs — для кнопки «Отменить и удалить» (просьба 04.08): каждый
                # {"group_id", "ref"} — ref = WhatsApp WAMessageKey ЭТОГО сообщения,
                # без него отозвать «для всех» задним числом невозможно.
                sent_refs = [{"group_id": str(x.get("group_id")), "ref": x.get("key")}
                             for x in (st.get("sent") or []) if x.get("key")]
                log.info("WA acc=%s рассылка завершена ok=%s err=%s",
                         self.account_id, st.get("ok"), st.get("error"))
                return {"ok": st.get("ok", 0), "error": st.get("error", 0),
                        "total": st.get("total", len(group_ids)), "failed": failed,
                        "sent_refs": sent_refs}
        log.warning("WA acc=%s не дождался результата рассылки (%ss)", self.account_id, budget)
        return {"ok": 0, "error": 0, "total": len(group_ids), "failed": []}

    async def send_dm(self, peer: str, text: str) -> bool:
        """Личное холодное сообщение лиду (просьба 17.08 — раньше WhatsApp вообще
        не участвовал в автооффере лидам, только MAX и Telegram). Отдельного
        эндпоинта в воркере не заводим: /send и так рассылка ПО СПИСКУ id, а
        jidOf() на его стороне пропускает личный JID (там уже есть "@") без
        изменений — значит рассылка из ОДНОГО получателя это и есть личка.

        peer — полный JID лида (например "79991234567@s.whatsapp.net"), это
        то, что уже лежит в lead.external_id: participant-jid из group-чата,
        где собирался лид (см. worker.js, messages.upsert), у WhatsApp это
        всегда телефон, ничего резолвить дополнительно не нужно.

        Бюджет ожидания короче, чем у batch-рассылки в group_ids: здесь всегда
        РОВНО одно сообщение, а не десятки чатов подряд с паузами воркера
        между ними."""
        target = str(peer or "").strip()
        if not target:
            return False
        res = await WORKER.post("/send", {
            "account_id": str(self.account_id), "text": text, "group_ids": [target],
        })
        if not res or res.get("error") or not res.get("accepted", True):
            log.warning("WA send_dm acc=%s -> %s: %s", self.account_id, peer,
                       (res or {}).get("error", "воркер не ответил"))
            return False
        batch_id = res.get("batch_id")
        if not batch_id:
            return True  # старый воркер без /send_status — считаем принятым
        for _ in range(20):                          # ~20с на ОДНО сообщение с запасом
            await asyncio.sleep(1)
            st = await WORKER.get("/send_status", {"batch_id": batch_id})
            if not st or st.get("error") == "unknown batch":
                break
            if st.get("done"):
                return bool(st.get("ok", 0))
        log.warning("WA send_dm acc=%s -> %s: не дождался результата", self.account_id, peer)
        return False

    async def delete_sent(self, refs: list[dict]) -> dict:
        """Отозвать «для всех» уже отправленные сообщения (кнопка «Отменить рассылку»
        после того, как часть пачки успела уйти). refs — [{"group_id","ref"}] из
        sent_refs выше. WhatsApp может отклонить отзыв (истекло окно) — это НЕ
        трактуется как ошибка воркера, просто часть not deleted."""
        if not refs:
            return {"deleted": 0, "failed": 0, "failed_groups": []}
        items = [{"group_id": r["group_id"], "key": r["ref"]} for r in refs if r.get("ref")]
        res = await WORKER.post("/delete", {"account_id": str(self.account_id), "items": items})
        if not res or res.get("error"):
            reason = (res or {}).get("error", "воркер не ответил")
            log.warning("WA acc=%s удаление НЕ выполнено: %s", self.account_id, reason)
            return {"deleted": 0, "failed": len(items),
                    "failed_groups": [i["group_id"] for i in items]}
        return {"deleted": res.get("deleted", 0), "failed": res.get("failed", 0),
                "failed_groups": res.get("failed_groups", [])}

    async def list_groups(self) -> list[dict]:
        res = await WORKER.get("/groups", {"account_id": str(self.account_id)})
        return (res or {}).get("groups", []) if res else []

    async def pop_activity(self) -> dict:
        """Забрать счётчики входящих по группам (воркер обнуляет их при чтении).
        {jid: n} — Python складывает это в БД по дням, чтобы рейтинг переживал рестарт."""
        res = await WORKER.get("/activity", {"account_id": str(self.account_id)})
        return (res or {}).get("activity", {}) if res else {}

    async def fetch_senders(self, group_id: str = "", since_days: int = 30,
                            limit: int = 300) -> list[dict]:
        """Авторы сообщений в рабочих чатах — лидогенерация по WhatsApp.

        ⚠️ ОТЛИЧИЕ ОТ MAX И TELEGRAM. Там мы читаем историю чата и параметры
        since_days/limit имеют смысл. Здесь истории НЕТ: Baileys её не отдаёт,
        поэтому воркер копит авторов в реальном времени с момента подключения,
        а мы забираем накопленное разом по ВСЕМ чатам сразу (group_id не
        используется, оставлен ради единой сигнатуры с другими адаптерами).
        Практический смысл: база по WhatsApp растёт со дня подключения, а не
        задним числом. Забранное воркер обнуляет — второй раз то же не придёт.

        jid участника у WhatsApp — это его ТЕЛЕФОН, поэтому здесь контакт
        известен всегда (в отличие от Telegram, где он чаще скрыт).
        """
        res = await WORKER.get("/senders", {"account_id": str(self.account_id)})
        raw = (res or {}).get("senders", {}) if res else {}
        out = []
        for jid, row in (raw or {}).items():
            head, _, domain = str(jid).partition("@")
            head = head.split(":")[0]
            # ⚠️ ДВА ВИДА АДРЕСАЦИИ, и телефон есть только в одном.
            # `79991112233@s.whatsapp.net` — классический jid, голова = номер.
            # `210084533686313@lid` — новая приватная адресация WhatsApp: число
            # есть, но это НЕ телефон, а внутренний идентификатор. Проверено на
            # живых данных 10.08: в группах приходит именно @lid, и если
            # отбрасывать такие записи (как я сделал в первой версии), в базу не
            # попадёт БОЛЬШИНСТВО контактов. Пишем их без телефона: имя из
            # pushName есть, и написать человеку по такому jid можно.
            is_phone = domain.startswith("s.whatsapp.net") and head.isdigit()
            out.append({
                "uid": str(jid),
                "phone": head if is_phone else "",
                "name": (row or {}).get("name", "") or "",
                "username": "",
                "msg_count": int((row or {}).get("count", 1) or 1),
                "sample_text": (row or {}).get("sample", "") or "",
                "chat": (row or {}).get("chat", "") or "",
            })
        return out

    async def fetch_replies(self) -> list[dict]:
        """Ответы людей на наши разосланные заявки (quoted-сообщения).

        Воркер копит их в реальном времени и отдаёт разом, очищая очередь —
        поэтому один ответ приходит сюда ровно один раз. Сопоставление «на какую
        именно заявку ответили» делает движок: воркер про наши id ничего не знает.
        """
        res = await WORKER.get("/replies", {"account_id": str(self.account_id)})
        rows = (res or {}).get("replies", []) if res else []
        out = []
        for r in rows or []:
            if not (r or {}).get("quoted_ref"):
                continue
            out.append({
                "chat_id": str(r.get("chat_id") or ""),
                "reply_ref": str(r.get("reply_ref") or ""),
                "quoted_ref": str(r.get("quoted_ref") or ""),
                "author": str(r.get("author") or ""),
                "author_id": str(r.get("author_id") or ""),
                "text": str(r.get("text") or ""),
            })
        return out

    def set_sources(self, chat_ids) -> None:
        """Назначить чаты-источники заявок (WhatsApp-источник). Огонь-и-забыл:
        воркер начнёт складывать сообщения этих групп в очередь /incoming."""
        self._source_ids = [str(x) for x in (chat_ids or [])]
        asyncio.create_task(self._push_sources())

    async def _push_sources(self):
        try:
            await WORKER.post("/set_source", {
                "account_id": str(self.account_id),
                "chat_ids": getattr(self, "_source_ids", []),
            })
        except Exception as e:
            log.warning("WA acc=%s не удалось задать источники: %s", self.account_id, e)

    async def pop_incoming(self) -> list[dict]:
        """Забрать новые входящие заявки из чата-источника (воркер чистит очередь).
        [{chat_id, msg_id, text}] — Python прогоняет их через разбор #заявка."""
        res = await WORKER.get("/incoming", {"account_id": str(self.account_id)})
        return (res or {}).get("messages", []) if res else []

    async def create_group(self, title: str) -> dict | None:
        res = await WORKER.post("/create_group", {"account_id": str(self.account_id), "subject": title})
        if not res or res.get("error"):
            return None
        return {"chat_id": res.get("group_id", ""), "invite": res.get("invite", "")}

    async def status(self) -> dict:
        return await WORKER.get("/status", {"account_id": str(self.account_id)}) or {}

    async def stop(self):
        self.started = False
