# -*- coding: utf-8 -*-
"""
Боевой Telegram-адаптер (Telethon): интерактивный логин аккаунта-рассыльщика,
слушатель чата-источника и рассылка по группам.

Логин ведёт САМ клиент через свой бот-кабинет (телефон → код → 2FA). Telethon-
логин пошаговый и требует, чтобы ОДИН и тот же клиент жил между отправкой кода и
вводом кода → держим клиент в памяти в реестре _LOGINS по account_id.

Сессия после логина сохраняется СТРОКОЙ (StringSession) и шифруется на уровне
repo (app.crypto). В открытом виде на диск не пишется.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass

from telethon import TelegramClient, events
from telethon.errors import (
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    SessionPasswordNeededError,
    PasswordHashInvalidError,
)
from telethon.sessions import StringSession
from telethon.tl.functions.account import UpdateStatusRequest
from telethon.tl.types import Channel, Chat

from app import config

log = logging.getLogger("tg_adapter")


def _proxy_tuple(proxy_url: str):
    """socks5://host:port → кортеж для Telethon. Пусто → None."""
    if not proxy_url:
        return None
    try:
        import socks  # из python-socks/pysocks
    except Exception:
        log.warning("proxy указан, но модуль socks не установлен — иду без прокси")
        return None
    m = proxy_url.replace("socks5://", "").split(":")
    host = m[0]
    port = int(m[1]) if len(m) > 1 else 1080
    return (socks.SOCKS5, host, port)


@dataclass
class _LoginCtx:
    client: TelegramClient
    phone: str
    phone_code_hash: str
    qr: object = None       # telethon QRLogin при входе по QR
    gen: int = 0            # поколение логина: растёт при каждом новом begin_*


_LOGINS: dict[int, _LoginCtx] = {}
# Счётчик поколений логина по аккаунту. Нужен, чтобы БРОШЕННЫЙ фоновый цикл QR
# (когда пользователь переключился QR→код или перевыпустил QR) понял, что его
# сессию заменили, и тихо вышел — а не показывал ложную «сессия истекла» и не
# отключал ТОЛЬКО ЧТО созданный клиент нового способа входа.
_LOGIN_GEN: dict[int, int] = {}


def _next_gen(account_id: int) -> int:
    _LOGIN_GEN[account_id] = _LOGIN_GEN.get(account_id, 0) + 1
    return _LOGIN_GEN[account_id]


class LoginStep:
    NEED_CODE = "need_code"
    NEED_SCAN = "need_scan"  # QR сгенерирован, ждём скан с телефона
    NEED_2FA = "need_2fa"
    DONE = "done"
    ERROR = "error"
    SUPERSEDED = "superseded"  # этот логин заменён более новым — тихо прекратить


@dataclass
class LoginResult:
    step: str
    session: str = ""       # StringSession при DONE
    error: str = ""
    qr_url: str = ""        # tg://login?token=... при NEED_SCAN
    gen: int = 0            # поколение логина (для сверки в фоновом цикле)


# ---------------------- device-фингерпринт (просьба 15.08) -------------------
# Без явных device_model/system_version/app_version Telethon подставляет свои
# дефолты: device_model='PC 64bit', system_version=<реальная версия ОС сервера>,
# app_version=<ВЕРСИЯ САМОЙ БИБЛИОТЕКИ TELETHON> (telegrambaseclient.py:388-390
# в самом Telethon — `app_version=app_version or self.__version__`). Последнее —
# прямая улика: в «Настройки → Устройства» у владельца висело бы приложение с
# версией вроде «1.38.1» — номер версии автоматизатора, не Telegram. И это ОДНА
# И ТА ЖЕ строка на ВСЕХ аккаунтах сразу — тот же паттерн «один фингерпринт на
# много номеров», что уже нашли и починили у WhatsApp (Browsers.ubuntu('Chrome')).
#
# Строки ниже — правдоподобные, но НЕ сверенные с точными актуальными версиями
# приложений (это не критично: цель не имитировать конкретный билд, а не
# выдавать одинаковую и явно нечеловеческую строку на всех аккаунтах разом).
# Профиль выбирается ДЕТЕРМИНИРОВАННО по account_id — стабильно на весь срок
# жизни аккаунта (настоящий телефон не меняет модель на каждом реконнекте), но
# РАЗНО между разными аккаунтами этого сервера.
#
# app_version хранится БЕЗ последнего числа: патч дописывается отдельно из хэша
# того же account_id. Иначе профилей всего 6, и совпадения не редкость, а
# закономерность — на живой базе аккаунты 12 и 18 (ОБА у одной конторы, с
# ОДНОГО IP) при выборе через `account_id % 6` получали побайтово одинаковый
# «Samsung SM-G991B / 13 / 10.14.0». Это ровно тот паттерн «один фингерпринт на
# несколько номеров», против которого правка и делалась. С патчем вариантов
# 6 × 20 = 120, и совпадение на 3-7 аккаунтах конторы становится маловероятным.
_DEVICE_PROFILES = [
    ("Samsung SM-G991B", "13", "10.14"),
    ("Xiaomi 22101316G", "13", "10.13"),
    ("iPhone 14", "17.4.1", "10.12"),
    ("Desktop", "Windows 11", "4.16"),
    ("Pixel 7", "14", "10.14"),
    ("Redmi Note 12", "13", "10.13"),
]


def _device_profile(account_id: int) -> tuple[str, str, str]:
    """Сгенерировать профиль для НОВОГО логина. Для уже живущего аккаунта брать
    не отсюда, а из сохранённого device_fp — см. parse_device_fp()."""
    # md5, а не `% len(...)`: остаток от деления даёт систематические коллизии
    # у соседних id с шагом, кратным числу профилей (12 и 18 при шести профилях).
    # Хэш разносит их независимо от того, какие id выдала база.
    h = int(hashlib.md5(f"tgdev:{int(account_id or 0)}".encode("utf-8")).hexdigest()[:8], 16)
    model, system_version, app_base = _DEVICE_PROFILES[h % len(_DEVICE_PROFILES)]
    patch = (h >> 8) % 20
    return model, system_version, f"{app_base}.{patch}"


def dump_device_fp(profile: tuple[str, str, str]) -> str:
    """Профиль → строка для хранения в accounts.device_fp."""
    return "|".join(profile)


def parse_device_fp(raw: str) -> tuple[str, str, str] | None:
    """Сохранённый профиль → кортеж. None — не сохранён (старый аккаунт).

    None ОБЯЗАН означать «ничего не подставлять»: сессия, авторизованная до
    появления этого поля, уже живёт с дефолтами Telethon, и подмена устройства
    на ходу — это ровно то «прыгающее устройство», от которого мы защищаемся.
    """
    parts = (raw or "").split("|")
    if len(parts) == 3 and all(p.strip() for p in parts):
        return parts[0], parts[1], parts[2]
    return None


def _client_kwargs(device: tuple[str, str, str] | None) -> dict:
    """Аргументы устройства для TelegramClient. Пусто = дефолты Telethon."""
    if not device:
        return {}
    return {"device_model": device[0], "system_version": device[1],
            "app_version": device[2]}


def _new_client(proxy: str = "", account_id: int = 0,
                device: tuple[str, str, str] | None = None) -> TelegramClient:
    # На логине device задаётся всегда (вызывающий берёт _device_profile и
    # сохраняет его в БД тем же значением) — так новый аккаунт сразу получает
    # постоянное устройство, а не вычисляемое заново на каждом старте.
    if device is None:
        device = _device_profile(account_id)
    return TelegramClient(
        StringSession(),
        int(config.OWNER_TG_API_ID),
        config.OWNER_TG_API_HASH,
        proxy=_proxy_tuple(proxy or config.DEFAULT_PROXY),
        **_client_kwargs(device),
    )


async def begin_login(account_id: int, phone: str, proxy: str = "") -> LoginResult:
    """Шаг 1: подключиться и отправить код на телефон клиента."""
    # Предыдущий незавершённый логин закрываем С ОТКЛЮЧЕНИЕМ клиента (иначе прошлый
    # Telethon-клиент оставался жить на сокете — утечка). Поколение растёт, поэтому
    # брошенный QR-цикл (если был) распознает подмену и не тронет новый клиент.
    gen = _next_gen(account_id)
    await _drop_login(account_id, disconnect=True)
    client = _new_client(proxy, account_id=account_id)
    try:
        await client.connect()
        if await client.is_user_authorized():
            sess = client.session.save()
            await client.disconnect()
            return LoginResult(LoginStep.DONE, session=sess, gen=gen)
        sent = await client.send_code_request(phone)
        _LOGINS[account_id] = _LoginCtx(client, phone, sent.phone_code_hash, gen=gen)
        return LoginResult(LoginStep.NEED_CODE, gen=gen)
    except Exception as e:
        await _safe_disconnect(client)
        return LoginResult(LoginStep.ERROR, error=str(e), gen=gen)


async def submit_code(account_id: int, code: str) -> LoginResult:
    """Шаг 2: ввести код. Если включён облачный пароль → NEED_2FA."""
    ctx = _LOGINS.get(account_id)
    if not ctx:
        return LoginResult(LoginStep.ERROR, error="сессия логина истекла, начните заново")
    try:
        await ctx.client.sign_in(ctx.phone, code=code, phone_code_hash=ctx.phone_code_hash)
        sess = ctx.client.session.save()
        await _drop_login(account_id, disconnect=True)
        return LoginResult(LoginStep.DONE, session=sess)
    except SessionPasswordNeededError:
        return LoginResult(LoginStep.NEED_2FA)
    except PhoneCodeInvalidError:
        return LoginResult(LoginStep.ERROR, error="неверный код")
    except PhoneCodeExpiredError:
        return LoginResult(LoginStep.ERROR, error="код истёк")
    except Exception as e:
        return LoginResult(LoginStep.ERROR, error=str(e))


async def begin_qr_login(account_id: int, proxy: str = "") -> LoginResult:
    """Вход по QR-коду — второй способ рядом с кодом.

    Код, набранный в любом чате Telegram, сервер часто аннулирует («Telegram
    остановил вход»), а QR клиент просто сканирует с телефона — коду неоткуда
    «утечь». Телефон для самого входа не нужен, номер храним лишь как имя аккаунта.
    """
    gen = _next_gen(account_id)
    await _drop_login(account_id, disconnect=True)
    client = _new_client(proxy, account_id=account_id)
    try:
        await client.connect()
        qr = await client.qr_login()
        _LOGINS[account_id] = _LoginCtx(client, "", "", qr=qr, gen=gen)
        return LoginResult(LoginStep.NEED_SCAN, qr_url=qr.url, gen=gen)
    except Exception as e:
        await _safe_disconnect(client)
        return LoginResult(LoginStep.ERROR, error=str(e), gen=gen)


async def wait_qr(account_id: int, gen: int = 0, timeout: float = 25) -> LoginResult:
    """Ждать скан QR. Токен живёт ~30 секунд: по таймауту сами выпускаем новый.

    gen — поколение логина, которое запустил вызывающий цикл. Если в _LOGINS уже
    ДРУГОЕ поколение (пользователь переключился на код / перевыпустил QR / начал
    заново), возвращаем SUPERSEDED и НИЧЕГО не трогаем: иначе брошенный цикл
    отключал бы только что созданный клиент нового входа и слал ложную ошибку.
    """
    ctx = _LOGINS.get(account_id)
    if not ctx or (gen and ctx.gen != gen):
        return LoginResult(LoginStep.SUPERSEDED, gen=gen)
    if ctx.qr is None:
        return LoginResult(LoginStep.ERROR, error="сессия логина истекла, начните заново", gen=gen)

    def _drop_if_mine():
        # Отключаем/чистим ТОЛЬКО если в реестре всё ещё НАШ ctx (не заменён).
        if _LOGINS.get(account_id) is ctx:
            return _drop_login(account_id, disconnect=True)
        return None

    try:
        await ctx.qr.wait(timeout)
        sess = ctx.client.session.save()
        await _drop_if_mine()
        return LoginResult(LoginStep.DONE, session=sess, gen=gen)
    except SessionPasswordNeededError:
        # клиент остаётся в _LOGINS — облачный пароль дойдёт через submit_password
        return LoginResult(LoginStep.NEED_2FA, gen=gen)
    except (asyncio.TimeoutError, TimeoutError):
        # За время ожидания нас могли заменить — тогда recreate() дёрнул бы чужой
        # клиент. Сверяемся перед перевыпуском.
        if _LOGINS.get(account_id) is not ctx:
            return LoginResult(LoginStep.SUPERSEDED, gen=gen)
        try:
            await ctx.qr.recreate()
            return LoginResult(LoginStep.NEED_SCAN, qr_url=ctx.qr.url, gen=gen)
        except Exception as e:
            await _drop_if_mine()
            return LoginResult(LoginStep.ERROR, error=str(e), gen=gen)
    except Exception as e:
        await _drop_if_mine()
        return LoginResult(LoginStep.ERROR, error=str(e), gen=gen)


async def resend_code(account_id: int) -> LoginResult:
    """Запросить НОВЫЙ код (после истечения/аннулирования), не начиная с номера."""
    ctx = _LOGINS.get(account_id)
    if not ctx:
        return LoginResult(LoginStep.ERROR, error="сессия логина истекла, начните заново")
    try:
        sent = await ctx.client.send_code_request(ctx.phone)
        ctx.phone_code_hash = sent.phone_code_hash
        return LoginResult(LoginStep.NEED_CODE)
    except Exception as e:
        return LoginResult(LoginStep.ERROR, error=str(e))


async def submit_password(account_id: int, password: str) -> LoginResult:
    """Шаг 3: облачный пароль (2FA)."""
    ctx = _LOGINS.get(account_id)
    if not ctx:
        return LoginResult(LoginStep.ERROR, error="сессия логина истекла, начните заново")
    try:
        await ctx.client.sign_in(password=password)
        sess = ctx.client.session.save()
        await _drop_login(account_id, disconnect=True)
        return LoginResult(LoginStep.DONE, session=sess)
    except PasswordHashInvalidError:
        return LoginResult(LoginStep.ERROR, error="неверный облачный пароль")
    except Exception as e:
        return LoginResult(LoginStep.ERROR, error=str(e))


async def _drop_login(account_id: int, disconnect: bool = False):
    ctx = _LOGINS.pop(account_id, None)
    if ctx and disconnect:
        await _safe_disconnect(ctx.client)


async def _safe_disconnect(client: TelegramClient):
    try:
        r = client.disconnect()
        if asyncio.iscoroutine(r):
            await r
    except Exception:
        pass


# Как часто напоминать Telegram, что этот аккаунт НЕ онлайн (секунды).
# Зачем — см. TelegramWorker._keep_offline. 0 полностью выключает механизм.
OFFLINE_STATUS_SEC = 60


# ------------------------------- worker --------------------------------------
class TelegramWorker:
    """Живой аккаунт: слушает источник и рассылает по группам.

    on_request(chat_id:int, message_id:int, text:str) — колбэк на входящую заявку
    из чата-источника (движок дальше решает маршрут и вызывает broadcast).
    """

    def __init__(self, session: str, proxy: str = "", account_id: int = 0,
                 device_fp: str = ""):
        # УСТРОЙСТВО БЕРЁТСЯ ИЗ БАЗЫ (device_fp), а не вычисляется здесь.
        # Вычисление на лету означало: поменяли формулу в коде — у всех живых
        # сессий разом сменилась «модель телефона». 17.08 так и произошло дважды
        # за день. Пустое поле = сессия старше этого механизма: подставлять ей
        # что-либо НЕЛЬЗЯ, она уже живёт с дефолтами Telethon, и подмена на ходу
        # и есть то «прыгающее устройство», от которого мы защищаемся.
        device = parse_device_fp(device_fp)
        self._client = TelegramClient(
            StringSession(session),
            int(config.OWNER_TG_API_ID),
            config.OWNER_TG_API_HASH,
            proxy=_proxy_tuple(proxy or config.DEFAULT_PROXY),
            **_client_kwargs(device),
        )
        self._on_request = None
        self._on_activity = None
        # Колбэк «человек ответил на наше сообщение» — движок сопоставит ответ с
        # разосланной заявкой. Необязательный: без него адаптер работает как раньше.
        self._on_reply = None
        self._source_ids: set[int] = set()
        self._started = False
        self.account_id = None   # задаёт движок — для маршрутизации заявок по менеджеру
        # Фоновая задача «я офлайн» — см. _keep_offline (пуши владельцу на телефон).
        self._offline_task: asyncio.Task | None = None

    async def start(self, source_chat_ids: list[int], on_request, on_activity=None,
                    on_reply=None):
        self._source_ids = {int(x) for x in source_chat_ids}
        self._on_request = on_request
        self._on_reply = on_reply        # ответы людей на разосланные заявки
        self._on_activity = on_activity  # sync-счётчик активности чатов (для приоритета живых групп)
        await self._client.connect()
        if not await self._client.is_user_authorized():
            raise RuntimeError("сессия аккаунта не авторизована")

        @self._client.on(events.NewMessage())
        async def _h(ev):
            try:
                # Считаем активность ВСЕХ чатов (до фильтра): по ней заявки уходят
                # в первую очередь в живые группы, а не в мёртвые. СВОИ сообщения не
                # считаем — иначе наши же рассылки накручивали бы рейтинг мёртвых групп.
                if self._on_activity and not getattr(ev, "out", False):
                    try:
                        self._on_activity(str(ev.chat_id))
                    except Exception:
                        pass
                # ОТВЕТЫ НА НАШИ ЗАЯВКИ. Единственный показатель результата: всё
                # остальное говорит лишь о проделанной работе. Telethon и так
                # получает все сообщения аккаунта, поэтому отдельный слушатель не
                # нужен — достаточно заметить, что человек ответил РЕПЛАЕМ.
                # На какое именно наше сообщение — разберётся движок; адаптер про
                # наши рассылки ничего не знает и знать не должен.
                if (self._on_reply and not getattr(ev, "out", False)
                        and getattr(ev, "is_reply", False)):
                    try:
                        quoted = getattr(ev, "reply_to_msg_id", None)
                        if quoted:
                            sender = await ev.get_sender()
                            name = " ".join(x for x in [
                                getattr(sender, "first_name", "") or "",
                                getattr(sender, "last_name", "") or ""] if x).strip()
                            await self._on_reply({
                                "chat_id": str(ev.chat_id),
                                "reply_ref": str(ev.id),
                                "quoted_ref": str(quoted),
                                "author": name or (getattr(sender, "username", "") or ""),
                                "author_id": str(getattr(ev, "sender_id", "") or ""),
                                "text": (ev.raw_text or "")[:500],
                                "account_id": self.account_id,
                            })
                    except Exception:
                        # поиск откликов не должен ломать приём заявок
                        log.debug("не разобрал ответ на заявку", exc_info=True)
                # FAIL-CLOSED: без настроенного чата-источника НИЧЕГО не считаем заявкой.
                # Раньше пустой фильтр означал «слушать всё» — и любое сообщение с тегом
                # из ЛЮБОГО чата аккаунта улетало в рассылку по сотням групп (спам).
                from app.engine.routing import accept_from_source
                if not accept_from_source(ev.chat_id, self._source_ids):
                    return
                if self._on_request:
                    # sender_id — автор заявки: по нему рассылаем «от его лица»
                    sid = getattr(ev, "sender_id", None)
                    suid = str(sid) if sid else None
                    await self._on_request(ev.chat_id, ev.id, ev.raw_text or "", False,
                                           self.account_id, suid)
            except Exception:
                log.exception("ошибка обработки входящего")

        @self._client.on(events.MessageEdited())
        async def _h_edit(ev):
            """Менеджер часто дописывает тег #заявка ПРАВКОЙ уже отправленного
            сообщения. Раньше такое событие игнорировалось и заявка не уходила вообще.
            Долгий реестр разосланных сообщений в handle_request не даст разослать
            повторно правку УЖЕ УШЕДШЕЙ заявки — а «дописал тег позже» продолжает
            работать (сообщение ещё не в реестре)."""
            try:
                from app.engine.routing import accept_from_source
                if not accept_from_source(ev.chat_id, self._source_ids):
                    return
                if self._on_request:
                    sid = getattr(ev, "sender_id", None)
                    suid = str(sid) if sid else None
                    await self._on_request(ev.chat_id, ev.id, ev.raw_text or "", True,
                                           self.account_id, suid)
            except Exception:
                log.exception("ошибка обработки правки сообщения")

        # Держим аккаунт «офлайн», чтобы владельцу шли пуши на телефон (см. _keep_offline).
        if self._offline_task is not None:
            self._offline_task.cancel()
        self._offline_task = (asyncio.create_task(self._keep_offline())
                              if OFFLINE_STATUS_SEC > 0 else None)
        self._started = True
        log.info("TelegramWorker запущен, источников: %d", len(self._source_ids))

    async def own_uid(self):
        """Собственный Telegram user-id аккаунта (для атрибуции автора заявки)."""
        try:
            me = await self._client.get_me()
            return str(me.id) if me is not None else None
        except Exception:
            return None

    async def describe_user(self, uid) -> str:
        """Имя пользователя Telegram по id — чтобы в отчёте владелец видел, КОГО
        подключить, а не голый id. Ошибки → пустая строка."""
        try:
            ent = await self._client.get_entity(int(uid))
            name = " ".join(x for x in (getattr(ent, "first_name", "") or "",
                                        getattr(ent, "last_name", "") or "") if x).strip()
            uname = getattr(ent, "username", None)
            if name and uname:
                return f"{name} (@{uname})"
            return name or (f"@{uname}" if uname else "")
        except Exception:
            return ""

    def set_sources(self, source_chat_ids: list[int]):
        """Обновить фильтр источников на живом воркере (без рестарта)."""
        self._source_ids = {int(x) for x in source_chat_ids}

    async def broadcast(self, text: str, group_ids: list[str], delay=(5, 15)) -> dict:
        """Разослать текст по группам со случайной паузой. Возвращает статистику."""
        import random
        from telethon.errors import FloodWaitError, PeerFloodError, UserBannedInChannelError
        ok = err = 0
        failed: list[str] = []
        account_error = ""
        # sent_refs — для кнопки «Отменить и удалить» (просьба 04.08): ref = id
        # отправленного сообщения В ЭТОМ чате, без него delete_messages не отзовёт
        # именно ЭТО сообщение.
        sent_refs: list[dict] = []
        for i, gid in enumerate(group_ids):
            try:
                entity = _parse_entity(gid)
                msg = await self._client.send_message(entity, text)
                ok += 1
                sent_refs.append({"group_id": str(gid), "ref": msg.id})
            except (FloodWaitError, PeerFloodError, UserBannedInChannelError,
                    ConnectionError, OSError) as e:
                # ЭТО ПРОБЛЕМА АККАУНТА, А НЕ ГРУППЫ: лимит/бан/обрыв. Такие группы
                # НЕ помечаем неудачными (иначе счётчик отключил бы сотни живых чатов)
                # и прекращаем рассылку с этого аккаунта до следующей заявки.
                # account_error обязателен: без него движок считал оставшиеся группы
                # доставленными и рапортовал клиенту «доставлено N из N».
                err += len(group_ids) - i
                account_error = f"{type(e).__name__}: {e}"
                log.error("аккаунт TG остановил рассылку (%s): %s — осталось %d групп",
                          type(e).__name__, e, len(group_ids) - i)
                break
            except Exception as e:
                err += 1
                failed.append(str(gid))
                log.warning("send %s err: %s", gid, e)
            # пауза только МЕЖДУ отправками — после последней ждать незачем
            if i < len(group_ids) - 1:
                await asyncio.sleep(random.uniform(*delay))
        return {"ok": ok, "error": err, "total": len(group_ids), "failed": failed,
                "account_error": account_error, "sent_refs": sent_refs}

    async def delete_sent(self, refs: list[dict]) -> dict:
        """Отозвать «для всех» уже отправленные сообщения (кнопка «Отменить рассылку»
        после того, как часть пачки успела уйти). refs — [{"group_id","ref"}], ref —
        id сообщения В ЭТОМ чате (из sent_refs, вернувшихся из broadcast)."""
        deleted = 0
        failed_groups: list[str] = []
        for r in refs:
            gid, msg_id = r.get("group_id"), r.get("ref")
            if msg_id is None:
                continue
            try:
                entity = _parse_entity(gid)
                await self._client.delete_messages(entity, [int(msg_id)])
                deleted += 1
            except Exception as e:
                failed_groups.append(str(gid))
                log.warning("TG delete %s msg=%s err: %s", gid, msg_id, e)
        return {"deleted": deleted, "failed": len(failed_groups), "failed_groups": failed_groups}

    async def history_counts(self, group_id: str, since, limit: int = 400) -> dict:
        """Сколько сообщений было в чате по дням за период (для стартового рейтинга).

        Нужно, чтобы после подключения аккаунта приоритет живых групп работал СРАЗУ,
        а не через неделю накопления. Идём от свежих к старым и обрываемся, как
        только вышли за период."""
        out: dict = {}
        try:
            entity = _parse_entity(group_id)
            async for m in self._client.iter_messages(entity, limit=limit):
                d = getattr(m, "date", None)
                if d is None:
                    continue
                if since is not None and d < since:
                    break
                out[d.date()] = out.get(d.date(), 0) + 1
        except Exception as e:
            log.debug("история %s недоступна: %s", group_id, e)
        return out

    async def send_dm(self, peer, text: str) -> bool:
        """Личное сообщение человеку — рассылка предложения продукта лидам.

        ⚠️ ПИШЕМ ПО @НИКУ, а не по числовому id. Telethon умеет отправлять по id
        только тем, кого ЭТОТ аккаунт уже «видел» (нужен access_hash из его
        кэша). Лиды собраны аккаунтом конторы, а пишет владелец сервиса со
        своего — для него эти люди незнакомцы, и отправка по id упадёт с
        «Could not find the input entity». По нику работает всегда.

        Ошибки АККАУНТА (FloodWait, PeerFlood, запрет писать) пробрасываем
        наверх: продолжать рассылку после них нельзя — так зарабатывают бан.
        Ошибку КОНКРЕТНОГО адресата (нет такого ника, закрыл личку) гасим и
        идём дальше: один недоступный человек не повод останавливать всё.
        """
        from telethon.errors import (FloodWaitError, PeerFloodError,
                                     UserPrivacyRestrictedError, UserIsBlockedError)
        target = str(peer or "").strip()
        if not target:
            return False
        if target.isdigit() or (target.startswith("-") and target[1:].isdigit()):
            target = int(target)
        try:
            await self._client.send_message(target, text)
            return True
        except (FloodWaitError, PeerFloodError) as e:
            # Это лимит на АККАУНТ — дальше слать нельзя ни при каких условиях.
            raise RuntimeError(f"аккаунт ограничен Telegram ({type(e).__name__}): {e}") from e
        except (UserPrivacyRestrictedError, UserIsBlockedError, ValueError) as e:
            log.info("лид %s недоступен: %s", peer, e)
            return False
        except Exception as e:
            log.warning("лид %s: не отправлено (%s)", peer, e)
            return False

    async def fetch_senders(self, group_id: str, since_days: int = 30,
                            limit: int = 300) -> list[dict]:
        """Кто САМ писал в этом чате за период — лидогенерация по Telegram.

        Только читает историю через УЖЕ ЖИВОЙ клиент и ничего не отправляет.
        Ошибку чтения чата пробрасываем наверх (как в MAX-адаптере): «0 авторов»
        из-за отсутствия прав нельзя показывать владельцу как «там никто не
        писал» — это разные вещи, и во втором случае чинить нечего.

        Телефон Telegram отдаёт редко (только если человек открыл его в
        настройках приватности) — берём, когда есть: он позволяет схлопнуть
        одного человека, пришедшего ещё и из WhatsApp.
        """
        import datetime as _d
        since = _d.datetime.now(_d.timezone.utc) - _d.timedelta(days=since_days)
        entity = _parse_entity(group_id)
        out: dict[str, dict] = {}
        async for m in self._client.iter_messages(entity, limit=limit):
            d = getattr(m, "date", None)
            if d is not None and d < since:
                break                       # история идёт от свежих к старым
            if getattr(m, "out", False):
                continue                    # свои сообщения не считаем
            sender_id = getattr(m, "sender_id", None)
            if not sender_id:
                continue                    # анонимный админ / канал-автор
            uid = str(sender_id)
            txt = (getattr(m, "message", None) or "").strip()
            row = out.get(uid)
            if row is None:
                sender = None
                try:
                    sender = await m.get_sender()
                except Exception:
                    pass
                if sender is not None and getattr(sender, "bot", False):
                    continue                # боты нам не лиды
                name = " ".join(x for x in [getattr(sender, "first_name", "") or "",
                                            getattr(sender, "last_name", "") or ""] if x).strip()
                row = out[uid] = {
                    "uid": uid,
                    "name": name or (getattr(sender, "username", "") or ""),
                    "username": getattr(sender, "username", "") or "",
                    "phone": getattr(sender, "phone", "") or "",
                    "msg_count": 0,
                    "sample_text": "",
                }
            row["msg_count"] += 1
            if txt and not row["sample_text"]:
                row["sample_text"] = txt[:300]
        return list(out.values())

    async def list_groups(self) -> list[dict]:
        """Список групп/каналов аккаунта — чтобы клиент выбрал получателей."""
        out = []
        async for d in self._client.iter_dialogs():
            ent = d.entity
            if isinstance(ent, (Chat, Channel)) and getattr(d, "is_group", False):
                out.append({"group_id": str(d.id), "title": d.name or ""})
        return out

    async def create_group(self, title: str) -> dict:
        """Создать супергруппу-источник и вернуть {chat_id, invite}."""
        from telethon.tl.functions.channels import CreateChannelRequest
        from telethon.tl.functions.messages import ExportChatInviteRequest
        from telethon import utils
        res = await self._client(CreateChannelRequest(
            title=title[:128], about="Группа для заявок с хештегом #заявка", megagroup=True))
        ch = res.chats[0]
        chat_id = utils.get_peer_id(ch)   # маркированный id (-100…), как в ev.chat_id
        link = ""
        try:
            inv = await self._client(ExportChatInviteRequest(ch))
            link = getattr(inv, "link", "") or ""
        except Exception as e:
            log.warning("export invite err: %s", e)
        return {"chat_id": str(chat_id), "invite": link}

    async def join_group(self, invite: str) -> dict:
        """Войти в группу-источник ПО ССЫЛКЕ-ПРИГЛАШЕНИЮ (как у Арконы) и вернуть
        {chat_id, title}. Понимает приватную ссылку (t.me/+HASH, t.me/joinchat/HASH)
        и публичную (@username, t.me/username). Уже участник — просто возвращаем чат."""
        import re
        from telethon import utils
        from telethon.tl.functions.messages import (
            ImportChatInviteRequest, CheckChatInviteRequest)
        from telethon.tl.functions.channels import JoinChannelRequest
        inv = (invite or "").strip()
        # приватная ссылка-приглашение
        m = re.search(r"(?:t\.me/|telegram\.me/)(?:joinchat/|\+)([A-Za-z0-9_+-]+)", inv)
        if m:
            hsh = m.group(1)
            try:
                upd = await self._client(ImportChatInviteRequest(hsh))
                ch = upd.chats[0]
            except Exception as e:
                se = str(e).lower()
                if "already" in se or "participant" in se:
                    chk = await self._client(CheckChatInviteRequest(hsh))
                    ch = getattr(chk, "chat", None)
                    if ch is None:
                        raise
                else:
                    raise
            return {"chat_id": str(utils.get_peer_id(ch)), "title": getattr(ch, "title", "") or ""}
        # публичная @username / t.me/username
        m2 = re.search(r"(?:t\.me/|telegram\.me/|@)([A-Za-z][A-Za-z0-9_]{3,})", inv)
        uname = (m2.group(1) if m2 else inv).lstrip("@")
        ent = await self._client.get_entity(uname)
        try:
            await self._client(JoinChannelRequest(ent))
        except Exception:
            pass  # вероятно, уже участник — не критично
        return {"chat_id": str(utils.get_peer_id(ent)), "title": getattr(ent, "title", "") or ""}

    async def _keep_offline(self):
        """Напоминать Telegram, что аккаунт НЕ онлайн — иначе владелец не получает
        пуши на телефон.

        Та же болезнь, что вылечили в WhatsApp 12.08 (жалоба Анара: «люди пишут, я не
        вижу»). Telegram придерживает пуши на другие устройства, пока считает, что
        человек сидит в сети, — а наша сессия живёт сутками и постоянно ходит в API
        (рассылка, обход диалогов, сбор лидов). Сам Telethon статус не выставляет
        (UpdateStatusRequest в библиотеке не вызывается нигде — проверено по исходникам
        1.38.1), но и «офлайн» о себе не заявляет, а серверная логика Telegram по коду
        не проверяется в принципе. Поэтому говорим прямо и регулярно.

        Почему в цикле, а не один раз при старте: каждый наш запрос к API способен
        вернуть аккаунт в онлайн, так что одноразового объявления не хватает —
        ровно на этом обожглись в WhatsApp, где presence отправлялся однократно.

        Побочная польза: номер перестаёт светиться контактам как «в сети» круглосуточно.
        """
        while True:
            try:
                await self._client(UpdateStatusRequest(offline=True))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # Сеть моргнула или сессия переподключается — не наша забота, повторим.
                log.debug("TG acc=%s статус «офлайн» не отправлен: %s", self.account_id, e)
            await asyncio.sleep(OFFLINE_STATUS_SEC)

    async def stop(self):
        if self._offline_task is not None:
            self._offline_task.cancel()
            self._offline_task = None
        await _safe_disconnect(self._client)
        self._started = False


def _parse_entity(gid: str):
    """group_id может быть числом (chat id) или @username."""
    gid = str(gid).strip()
    if gid.lstrip("-").isdigit():
        return int(gid)
    return gid
