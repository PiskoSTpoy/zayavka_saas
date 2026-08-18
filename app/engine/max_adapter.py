# -*- coding: utf-8 -*-
"""
Боевой MAX-адаптер (PyMax / maxapi-python). Портирован из референс-max_listener.py:
критичные монки-патчи pymax + интерактивный логин (телефон→код→2FA) и воркер
(слушатель источника + рассылка).

⚠️ Монки-патчи ОБЯЗАТЕЛЬНЫ: без них pymax 2.1.1 уходит в крэш-луп на новых типах
вложений/реакций и на переподключении по сохранённой сессии (боевой урок из
оригинала). Применяются один раз при импорте модуля.

Логин ведёт клиент через свой бот (как в Telegram): pymax по ходу client.start()
дёргает провайдеры кода/пароля — мы отдаём им значения из бота через futures.
Сессия хранится pymax'ом в work_dir на диске (по аккаунту), в открытый вид БД
не пишется.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os

import msgpack

from app import config

log = logging.getLogger("max_adapter")

# ------------------------- МОНКИ-ПАТЧИ pymax (порт) --------------------------
from pymax import Client  # noqa: E402
from pymax.api.auth import service as _max_svc  # noqa: E402
from pymax.protocol.tcp import payload as _max_payload  # noqa: E402
from pymax.config import ExtraConfig  # noqa: E402
# bind_api_model появился в 2.4.0: связывает разобранную модель с клиентом
# (нужен, чтобы у объектов работали методы вроде reply/download). Импортируем
# мягко — если библиотеку когда-нибудь откатят на 2.3.x, патч не должен падать
# на импорте, а просто вернёт модель как есть.
try:  # noqa: E402
    from pymax.api.binding import bind_api_model as _max_bind  # noqa: E402
except ImportError:  # pragma: no cover — старая версия библиотеки
    def _max_bind(_app, model):
        return model

_KNOWN_ATTACH = {"PHOTO", "VIDEO", "FILE", "STICKER", "AUDIO", "CONTROL",
                 "CONTACT", "CALL", "SHARE", "INLINE_KEYBOARD"}


def _clean_login_payload(p, fallback_token: str):
    """Причесать payload ответа LOGIN: подставить token и убрать превью/вложения,
    на которых спотыкается разбор."""
    if not p.get("token"):
        p["token"] = fallback_token
    chats = p.get("chats")
    if isinstance(chats, list):
        for ch in chats:
            if isinstance(ch, dict):
                ch.pop("lastMessage", None)
                ch.pop("pinnedMessage", None)

    def _strip_msg(m):
        if isinstance(m, dict):
            m.pop("attaches", None)
            m.pop("attachments", None)
            m.pop("attach", None)

    msgs = p.get("messages")
    if isinstance(msgs, dict):
        for _v in msgs.values():
            items = _v if isinstance(_v, list) else [_v]
            for x in items:
                _strip_msg(x)
    elif isinstance(msgs, list):
        for _m in msgs:
            _strip_msg(_m)
    return p


async def _patched_mobile_login(self):
    """Вход по токену: подставляем token, режем превью/вложения из логин-синка и
    ОБМЕНИВАЕМ токен, если MAX ответил только им.

    Боевой случай (подключение нового номера 29.07): сразу после ввода SMS-кода MAX
    на LOGIN отвечает одним лишь новым токеном — без profile и чатов. Модель
    LoginResponse требует profile, поэтому pydantic падал и человек видел в боте
    «1 validation error for LoginResponse», а номер так и не подключался. На деле это
    не ошибка, а обмен токена: надо сохранить новый и повторить LOGIN — со второго
    раза MAX отдаёт полный ответ.

    ⚠️ ОБНОВЛЕНО 17.08 под API maxapi-python 2.4.0. MAX начал отбивать старых
    клиентов («Приложение устарело / client.unsupported-version»), пришлось
    поднять библиотеку с 2.3.1 — а там mobile_login обзавёлся обязательными
    полями, которых в нашей копии патча не было:
      • chat_cache_fingerprint (ccf) — анти-бот отпечаток, считается
        fingerprint_generator'ом от версии приложения, device_id и calls_seed
        из ответа рукопожатия;
      • interactive — флаг из конфига;
      • ответ прогоняется через bind_api_model.
    Без них MAX либо не пускает, либо помечает клиента как подозрительного,
    поэтому повторяем оригинальную последовательность 2.4.0 один в один и
    добавляем СВЕРХ неё только наш обмен токена и чистку payload.
    """
    session = self.app.session
    if session is None:
        raise RuntimeError("No session available for login")
    if not self.app.handshake_response:
        raise RuntimeError("No handshake response available for login")
    if self.app.handshake_response.calls_seed is None:
        raise RuntimeError("MAX не прислал calls_seed в рукопожатии — вход невозможен")

    device_id = (self.app.session.device_id if self.app.session
                 else self.app.config.device.device_id)

    attempts = 3
    response = None
    for attempt in range(1, attempts + 1):
        # ccf считаем на КАЖДОЙ попытке: при обмене токена меняется session, а
        # отпечаток завязан на актуальные данные устройства и seed рукопожатия.
        ccf = self.app.fingerprint_generator.generate_fingerprint(
            version=self.app.config.device.user_agent.app_version,
            device_id=device_id,
            calls_seed=self.app.handshake_response.calls_seed,
            arch=self.app.config.device.user_agent.arch or "arm64-v8a",
        )
        sync = self.app.config.sync.resolve(session.sync)
        frame = _max_svc.SyncPayload.from_sync_state(
            user_agent=self.app.config.device.user_agent,
            token=session.token,
            sync=sync,
            chat_cache_fingerprint=ccf,
            interactive=self.app.config.interactive,
        )
        try:
            response = await self.app.invoke(_max_svc.Opcode.LOGIN, frame.to_payload())
        except Exception as exc:
            # Повторный LOGIN на УЖЕ авторизованной сессии MAX отбивает как
            # «Must be NEW session [proto.state]». Если это не первая попытка —
            # сессия уже установлена, повтор вреден: НЕ роняем вход, выходим с
            # тем ответом, что получили в первый раз (сессия сохранена на диск).
            if attempt > 1 and response is not None:
                log.info("MAX: повторный LOGIN отклонён (%s) — сессия уже активна, "
                         "использую первый ответ", exc)
                break
            raise
        p = getattr(response, "payload", None)
        if not isinstance(p, dict):
            break
        _clean_login_payload(p, session.token)

        if p.get("profile") or attempt == attempts:
            break

        # Профиля нет — принимаем новый токен и заходим ещё раз.
        new_token = p.get("token")
        if new_token and new_token != session.token:
            try:
                await self.app.store.update_token(session.token, new_token)
            except Exception as exc:
                log.debug("не удалось сохранить обменянный токен MAX: %s", exc)
            session.token = new_token
            self.app.session = session
            log.info("MAX вернул только токен — принял новый и повторяю вход (%d/%d)",
                     attempt, attempts)
        else:
            log.info("MAX вернул ответ без профиля — повторяю вход (%d/%d)",
                     attempt, attempts)
        await asyncio.sleep(1.5)

    login_response = _max_bind(
        self.app,
        _max_svc.require_payload_model(response, _max_svc.LoginResponse),
    )
    await self._update_session(login_response)
    return login_response


_max_svc.AuthService.mobile_login = _patched_mobile_login


# ─────────── ТОЛЬКО СВЕЖИЕ ВЕРСИИ ПРИЛОЖЕНИЯ (разбор 17.08) ───────────
# MAX начал отбивать вход с ошибкой «Приложение устарело, пожалуйста,
# обновитесь» (client.unsupported-version). Библиотека выбирает версию
# СЛУЧАЙНО из своего списка, причём в 2.4.0 — с вероятностью 10% из
# LEGACY_VERSIONS (заведомо старых). Для боевого сервиса это лотерея: часть
# попыток входа гарантированно отлетает, а выглядит это как «MAX моргает».
# Живому пользователю не нужна «правдоподобная разнородность» ценой отказов —
# оставляем только версии не ниже самой свежей минус небольшой запас, чтобы
# номера всё же не выглядели одним клоном.
def _install_fresh_version_policy() -> None:
    try:
        from pymax import config as _pcfg
    except Exception as e:      # pragma: no cover
        log.warning("MAX: не удалось применить политику свежих версий: %s", e)
        return
    versions = list(getattr(_pcfg, "APP_VERSIONS", ()) or ())
    if not versions:
        return
    top_build = max(v[1] for v in versions)
    # Держим верхушку списка: свежие сборки, но не одну-единственную.
    fresh = [v for v in versions if v[1] >= top_build - _FRESH_BUILD_WINDOW]
    if not fresh:
        fresh = [max(versions, key=lambda v: v[1])]
    _pcfg.PREFERRED_VERSION = fresh
    # LEGACY полностью отключаем: generate_user_agent берёт из него в 10%
    # случаев, и каждый такой заход — это отказ входа.
    _pcfg.LEGACY_VERSIONS = fresh
    log.info("MAX: разрешённые версии приложения — %s (самая свежая %s)",
             ", ".join(v[0] for v in fresh[:5]), fresh[0][0] if fresh else "?")


_FRESH_BUILD_WINDOW = 30    # сборок вниз от самой свежей
_install_fresh_version_policy()


def _hashable_pairs(pairs):
    out = {}
    for k, v in pairs:
        if isinstance(k, (list, dict)):
            try:
                k = json.dumps(k, ensure_ascii=False, sort_keys=True, default=str)
            except Exception:
                k = repr(k)
        elif isinstance(k, bytes):
            try:
                k = k.decode("utf-8")
            except Exception:
                k = k.hex()
        out[k] = v
    return out


def _scrub_attaches(obj):
    """Убираем вложения неизвестного типа (LOCATION и пр.) — иначе pydantic валит
    разбор Message/LoginResponse."""
    if isinstance(obj, dict):
        att = obj.get("attaches")
        if isinstance(att, list):
            cleaned = []
            for a in att:
                if isinstance(a, dict):
                    t = a.get("_type", a.get("type"))
                    t = t.value if hasattr(t, "value") else t
                    if t not in _KNOWN_ATTACH:
                        continue
                cleaned.append(a)
            obj["attaches"] = cleaned
        els = obj.get("elements")
        if isinstance(els, list):
            # ElementAttributes у pymax жёстко требует url, а у анимоджи-элементов
            # его нет (только animojiLottieUrl) → ValidationError валил разбор
            # ЦЕЛОГО списка чатов в fetch_chats, и авто-подбор групп MAX давал 0.
            # attributes опциональны — безопаснее выбросить, чем чинить содержимое.
            for el in els:
                if isinstance(el, dict):
                    attrs = el.get("attributes")
                    if isinstance(attrs, dict) and "url" not in attrs:
                        el.pop("attributes", None)
        for v in obj.values():
            _scrub_attaches(v)
    elif isinstance(obj, list):
        for it in obj:
            _scrub_attaches(it)
    return obj


_orig_payload_decode = _max_payload.MsgpackPayloadCodec.decode


def _robust_unpack_first_dict(payload_bytes):
    """Разобрать msgpack-фрейм максимально терпимо и вернуть первый dict (или None).

    Штатный pymax-декод (payload.py) — `msgpack.unpackb` БЕЗ object_pairs_hook, поэтому
    падает на map со СПИСКОМ-КЛЮЧОМ («unhashable type: 'list'»). Плюс LOGIN-фрейм MAX
    бывает ПОТОКОМ из нескольких msgpack-объектов — на нём `unpackb` даёт ExtraData.
    `Unpacker`(стрим) + object_pairs_hook (списки-ключи → строки) снимает ОБА случая —
    подтверждено эмпирически. Раньше фолбэк был на `unpackb` и давился и тем и другим,
    из-за чего LOGIN-ответ считался пустым → повтор входа → «Must be NEW session»."""
    for _raw in (False, True):
        try:
            up = msgpack.Unpacker(raw=_raw, strict_map_key=False,
                                  object_pairs_hook=_hashable_pairs)
            up.feed(payload_bytes)
            for val in up:
                if isinstance(val, dict):
                    return val
        except Exception:
            continue
    return None


def _safe_payload_decode(self, payload_bytes):
    """Один непарсимый MAX-фрейм не должен ронять всё соединение."""
    if not payload_bytes:
        return {}
    try:
        obj = _orig_payload_decode(self, payload_bytes)
    except Exception as exc:
        obj = _robust_unpack_first_dict(payload_bytes)
        if obj is None:
            try:
                _max_payload.logger.warning("пропускаю непарсимый MAX-фрейм: %s", exc)
            except Exception:
                pass
            return {}
    try:
        _scrub_attaches(obj)
    except Exception:
        pass
    return obj


_max_payload.MsgpackPayloadCodec.decode = _safe_payload_decode


def _lenient_parse_payload_list(response, key, model):
    """Один битый элемент (новый тип вложения, поле, которого нет в модели) не
    должен валить разбор ВСЕГО списка: fetch_chats падал целиком из-за одного
    чата с анимоджи, и авто-подбор групп MAX стабильно давал 0."""
    from pymax.api.response import payload_item
    items = payload_item(response, key) or []
    out = []
    for item in items:
        try:
            out.append(model.model_validate(item))
        except Exception as exc:
            log.warning("пропускаю битый %s в списке MAX: %s", model.__name__, exc)
    return out


# Патчим в каждом модуле-потребителе: from-import копирует символ в их namespace,
# так что правка только pymax.api.response ничего бы не изменила.
import pymax.api.response as _max_resp  # noqa: E402
import pymax.api.chats.service as _max_chats_svc  # noqa: E402
import pymax.api.messages.service as _max_msgs_svc  # noqa: E402
import pymax.api.users.service as _max_users_svc  # noqa: E402
for _mod in (_max_resp, _max_chats_svc, _max_msgs_svc, _max_users_svc):
    _mod.parse_payload_list = _lenient_parse_payload_list

log.info("монки-патчи pymax применены")


# ------------------------------- провайдеры ----------------------------------
class NoInteractiveLogin(Exception):
    """Автоподъёму нельзя просить SMS-код. Кидается провайдером, если pymax
    решил, что нужна интерактивная авторизация, а человек её не запрашивал."""


class _Provider:
    """Провайдер кода/пароля, управляемый извне (из бота) через future.

    🔴 РАЗБОР 18.08 («это бот хуярит?» — на живые номера прилетело 286 SMS).
    Провайдер обязан отвечать ТОЛЬКО когда человек сам начал вход из бота.
    Что произошло: MAX инвалидировал токены, pymax очистил сессию (файл
    session.db на диске остался, но таблица sessions внутри — ПУСТАЯ).
    Самопроверка движка раз в 5 минут видела существующий файл, поднимала
    аккаунт, pymax не находил сессию, объявлял «authentication required» и
    САМ дёргал этот провайдер за кодом — то есть заказывал у MAX новую SMS.
    Три номера × каждые 5 минут × сутки = поток кодов клиенту.

    Теперь провайдер по умолчанию ЗАКРЫТ (allow_interactive=False) и на
    запрос кода немедленно кидает NoInteractiveLogin. Открывает его только
    явный вход из бота (begin/submit_code). Это последний рубеж: даже если
    где-то в коде снова появится автоподъём мёртвой сессии, SMS клиенту не
    уйдёт — вход просто честно упадёт с понятной причиной.
    """

    def __init__(self, allow_interactive: bool = False):
        self.needed = asyncio.Event()
        self._future: asyncio.Future | None = None
        self.allow_interactive = allow_interactive

    async def _wait(self, phone: str) -> str:
        if not self.allow_interactive:
            # Автоматический подъём. Ни одного запроса к MAX за кодом.
            raise NoInteractiveLogin(
                "сессия MAX недействительна — нужен вход из кабинета "
                "(автоматический запрос SMS запрещён)")
        loop = asyncio.get_event_loop()
        self._future = loop.create_future()
        self.needed.set()
        return await self._future

    def provide(self, value: str) -> bool:
        if self._future and not self._future.done():
            self._future.set_result(value)
            self.needed.clear()
            return True
        return False

    async def get_code(self, phone: str) -> str:
        return await self._wait(phone)

    async def get_password(self, phone: str) -> str:
        return await self._wait(phone)


class LoginStep:
    NEED_CODE = "need_code"
    NEED_2FA = "need_2fa"
    DONE = "done"
    ERROR = "error"


def humanize_error(err: str) -> str:
    """Превратить техническую ошибку MAX в понятную человеку фразу с подсказкой.

    Клиент подключает свой номер и в случае сбоя видел сырой текст библиотеки
    («1 validation error for LoginResponse / profile / Field required …») — по нему
    невозможно понять ни что случилось, ни что делать дальше.
    """
    text = (err or "").strip()
    low = text.lower()
    if not text:
        return "MAX не ответил. Попробуйте подключить номер ещё раз."
    if "validation error" in low or "pydantic" in low:
        if "loginresponse" in low or "profile" in low:
            return ("MAX ответил не до конца — прислал токен, но не прислал профиль. "
                    "Обычно помогает повторить вход через минуту.")
        return ("MAX прислал ответ, который не удалось разобрать. "
                "Попробуйте ещё раз — если повторится, напишите администратору.")
    if "no session" in low:
        return "Сессия входа потерялась. Начните подключение номера заново."
    if any(w in low for w in ("timeout", "timed out", "connection", "unreachable",
                              "не удалось установить", "getaddrinfo")):
        return "MAX не отвечает — похоже на проблему со связью. Попробуйте через минуту."
    if any(w in low for w in ("code", "код")) and any(w in low for w in ("invalid", "wrong", "неверн")):
        return "MAX не принял код. Проверьте цифры и введите ещё раз."
    if len(text) > 200:
        text = text[:200] + "…"
    return text


# ------------------------------ аккаунт MAX ----------------------------------
class MaxAccount:
    """Логин + воркер в одном (client.start() и логинит, и держит polling)."""

    def __init__(self, account_id: int, phone: str, work_dir: str,
                 on_request=None, source_ids: set[int] | None = None, on_activity=None):
        self.account_id = account_id
        self.phone = phone
        self.work_dir = work_dir
        self.source_ids = set(source_ids or set())
        self._on_request = on_request
        self._on_activity = on_activity  # sync-счётчик активности чатов
        os.makedirs(work_dir, exist_ok=True)

        self.code_provider = _Provider()
        self.pass_provider = _Provider()
        self._logged_in = asyncio.Event()
        self._done = asyncio.Event()
        self._error: str = ""
        self._task: asyncio.Task | None = None
        self.started = False
        # stop() ставит этот флаг ДО cancel(): иначе retry-цикл в _run() успел бы
        # среагировать на обрыв соединения, вызванный самим close(), как на
        # транзитный сбой и попытался бы переподключиться уже после stop().
        self._stopping = False
        self._build_client()

    def _build_client(self) -> None:
        """(Пере)создаёт pymax.Client и вешает обработчики.

        Разбор 17.08 («бот лежит» вскоре после того, как _run() стал сам
        переподключаться при обрыве): САМ pymax уже переживает транзитные
        сетевые сбои внутри Client.start() — там свой while-True с asyncio.
        sleep(reconnect_delay), никуда наружу не отдающий управление. Мой
        внешний retry-цикл в _run() поначалу звал client.start() ПОВТОРНО на
        ОДНОМ И ТОМ ЖЕ объекте — а App.start() внутри тихо пропускает повтор
        («start skipped: app already started»), если состояние не сброшено
        ровно так, как ждёт pymax. Вырожденное поведение на повторных вызовах
        похоже и объясняет, почему процесс стал падать по вахтёру (heartbeat
        не обновлялся 3+ минуты) заметно чаще именно после этой правки.

        Свежий Client на КАЖДУЮ повторную попытку — тот же приём, что и так
        использует внешний self-heal (_start_tenant_max создаёt НОВЫЙ
        MaxAccount целиком на зомби-запись) — снимает риск залипания
        состояния между попытками, ничем не жертвуя."""
        self.client = Client(
            phone=self.phone,
            session_name="session.db",
            work_dir=self.work_dir,
            sms_code_provider=self.code_provider,
            password_provider=self.pass_provider,
            extra_config=ExtraConfig(reconnect=True, reconnect_delay=20.0),
        )

        @self.client.on_start()
        async def _on_start(_c=None):
            self._logged_in.set()
            self.started = True

        @self.client.on_message()
        async def _on_msg(msg, _c=None):
            try:
                cid = getattr(msg, "chat_id", None)
                sender = getattr(msg, "sender", None)
                txt = getattr(msg, "text", None) or ""
                # ПРИВАТНОСТЬ: раньше в лог на уровне INFO уходил текст и отправитель
                # КАЖДОГО сообщения всех чатов аккаунта, включая личную переписку
                # клиента. Теперь тело пишем только в DEBUG, а на INFO — сам факт.
                log.debug("[MAX in] acc=%s chat_id=%r sender=%r text=%r",
                          self.account_id, cid, sender, txt[:60])
                # Сравниваем по abs(): id группы MAX отрицательный, но при ручном
                # вводе источника минус может потеряться — так фильтр не даёт тихий дроп.
                # FAIL-CLOSED: без настроенного источника НИЧЕГО не считаем заявкой
                # (пустой фильтр раньше означал «слушать всё» → спам во все группы).
                # Активность ВСЕХ чатов (до фильтра) — для приоритета живых групп.
                # НО не считаем СВОИ сообщения: наши же рассылки накручивали бы рейтинг
                # мёртвых групп, и отсев по активности переставал работать.
                if self._on_activity and cid is not None and not self._is_own(sender):
                    try:
                        self._on_activity(str(cid))
                    except Exception:
                        pass
                from app.engine.routing import accept_from_source
                if not accept_from_source(cid, self.source_ids, match_abs=True):
                    log.debug("[MAX in] отсев: chat_id %r не в источниках", cid)
                    return
                log.info("[MAX in] сообщение из чата-источника %r", cid)
                if self._on_request:
                    # sender — id автора заявки: по нему рассылаем «от его лица»
                    suid = str(sender) if sender is not None else None
                    await self._on_request(cid, msg.id, txt, False, self.account_id, suid)
            except Exception:
                log.exception("ошибка обработки входящего MAX")

        @self.client.on_message_edit()
        async def _on_msg_edit(msg, _c=None):
            """Тег #заявка часто дописывают ПРАВКОЙ уже отправленного сообщения —
            без этого обработчика такая заявка не уходила в рассылку вообще.
            5-минутный дедуп ловит двойную доставку, а долгий реестр разосланных
            сообщений в handle_request отбивает повторную рассылку через часы
            (диспетчер часто дописывает правкой «ЗАКРЫТО»)."""
            try:
                cid = getattr(msg, "chat_id", None)
                sender = getattr(msg, "sender", None)
                txt = getattr(msg, "text", None) or ""
                from app.engine.routing import accept_from_source
                if not accept_from_source(cid, self.source_ids, match_abs=True):
                    return
                log.info("[MAX edit] правка сообщения в чате-источнике %r", cid)
                if self._on_request:
                    suid = str(sender) if sender is not None else None
                    await self._on_request(cid, msg.id, txt, True, self.account_id, suid)
            except Exception:
                log.exception("ошибка обработки правки MAX")

    async def _run(self):
        """ОДНА попытка. Переподключением занимаются ДВА механизма, которые
        уже были в проекте и работали: внутренний reconnect самого pymax
        (ExtraConfig(reconnect=True) — он переживает сетевые блипы, не
        отдавая управление сюда) и внешний self-heal раз в 5 минут
        (_start_tenant_max, который пересоздаёт воркер целиком).

        ⛔ СВОЙ retry-цикл здесь НЕ ДЕЛАТЬ. Пробовал 17.08 — стало хуже,
        откатано в тот же вечер:
          • свои попытки идут ПАРАЛЛЕЛЬНО внутреннему reconnect pymax, то
            есть по одному номеру одновременно долбятся два механизма;
          • при интерактивном «Войти в MAX» из бота фоновый цикл конкурирует
            за тот же номер с новым логином — MAX либо не присылает код,
            либо присылает, а ввод кода уходит в никуда (боевой случай:
            код 264763 введён и молча потерян);
          • разные учётные записи тенанта спотыкаются одновременно, и рой
            частых переподключений выглядит для MAX как флуд.
        Сам по себе `[SSL: APPLICATION_DATA_AFTER_CLOSE_NOTIFY]` раз в
        несколько минут — это серверная сторона MAX, кодом здесь не
        лечится; лечится только тем, что канал честно помечается мёртвым
        (см. account_live по .started) и поднимается self-heal'ом."""
        try:
            await self.client.start()  # блокирует: логин + polling
        except Exception as e:
            self._error = str(e)
        finally:
            # Клиент умер (обрыв/логаут) — снимаем признак «жив», иначе движок
            # продолжал считать аккаунт рабочим и слал в него каждую заявку,
            # получая массовые ошибки отправки (и отключая живые группы).
            self.started = False
            self._done.set()
            log.warning("MAX acc=%s: клиент остановлен%s", self.account_id,
                        f" ({self._error})" if self._error else "")

    async def _race(self, *events: asyncio.Event, timeout=60) -> str:
        """Ждём первое из событий: провайдер запросил / вошли / упали."""
        waiters = [asyncio.create_task(e.wait()) for e in events]
        try:
            await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waiters:
                w.cancel()
        if self._logged_in.is_set():
            return LoginStep.DONE
        if self._done.is_set():
            return LoginStep.ERROR
        if self.code_provider.needed.is_set():
            return LoginStep.NEED_CODE
        if self.pass_provider.needed.is_set():
            return LoginStep.NEED_2FA
        return LoginStep.ERROR

    async def begin(self) -> tuple[str, str]:
        """ЯВНЫЙ вход, начатый человеком из бота, — только здесь разрешаем
        провайдерам запрашивать SMS/пароль (см. _Provider и разбор 18.08)."""
        self.code_provider.allow_interactive = True
        self.pass_provider.allow_interactive = True
        self._task = asyncio.create_task(self._run())
        step = await self._race(self.code_provider.needed, self._logged_in, self._done)
        return step, self._error

    async def submit_code(self, code: str) -> tuple[str, str]:
        if not self.code_provider.provide(code):
            return LoginStep.ERROR, "нет активного запроса кода"
        step = await self._race(self.pass_provider.needed, self._logged_in, self._done)
        return step, self._error

    async def submit_password(self, password: str) -> tuple[str, str]:
        if not self.pass_provider.provide(password):
            return LoginStep.ERROR, "нет активного запроса пароля"
        # Ждём ТАКЖЕ повторный запрос пароля: при НЕВЕРНОМ пароле pymax просит его
        # заново (re-arm), и без этого события _race ждал бы полный таймаут 60с,
        # прежде чем вернуть NEED_2FA. Теперь неверный пароль отбивается сразу.
        step = await self._race(self.pass_provider.needed, self._logged_in, self._done)
        return step, self._error

    async def start_existing(self) -> bool:
        """Поднять аккаунт с УЖЕ сохранённой сессией (после рестарта). True — вошёл.

        Провайдеры остаются ЗАКРЫТЫМИ: если сессия недействительна, pymax
        получит NoInteractiveLogin вместо запроса SMS (разбор 18.08 — поток
        из 286 кодов клиенту, см. _Provider)."""
        self._task = asyncio.create_task(self._run())
        step = await self._race(self.code_provider.needed, self._logged_in, self._done, timeout=90)
        return step == LoginStep.DONE

    def set_sources(self, source_ids):
        """Обновить фильтр источников на живом воркере (без рестарта)."""
        self.source_ids = set(int(x) for x in source_ids)

    async def send_dm(self, uid, text: str) -> bool:
        """Личное сообщение пользователю по MAX id (лидогенерация 06.08: холодный
        оффер человеку, написавшему в чате спецтехники). client.get_chat_id
        вычисляет id личного чата ЛОКАЛЬНО (без похода на сервер) из пары
        (мой_id, его_id) — отдельного «начать диалог» не нужно."""
        try:
            my_id = self._my_id()
            if my_id is None:
                return False
            chat_id = self.client.get_chat_id(int(my_id), int(uid))
            msg = await self.client.send_message(chat_id, text)
            return msg is not None
        except Exception as e:
            log.warning("MAX send_dm %s -> %s err: %s", self.account_id, uid, e)
            return False

    async def broadcast(self, text: str, group_ids: list[str], delay=(3, 8)) -> dict:
        import random
        ok = err = 0
        failed: list[str] = []
        # sent_refs — для кнопки «Отменить и удалить» (просьба 04.08): ref = id
        # отправленного сообщения В ЭТОМ чате (chat_id уже известен по gid).
        sent_refs: list[dict] = []
        for i, gid in enumerate(group_ids):
            try:
                msg = await self.client.send_message(int(gid), text)
                ok += 1
                if msg is not None and getattr(msg, "id", None) is not None:
                    sent_refs.append({"group_id": str(gid), "ref": msg.id})
            except Exception as e:
                err += 1
                failed.append(str(gid))
                log.warning("MAX send %s err: %s", gid, e)
            if i < len(group_ids) - 1:
                await asyncio.sleep(random.uniform(*delay))
        return {"ok": ok, "error": err, "total": len(group_ids), "failed": failed,
                "sent_refs": sent_refs}

    async def delete_sent(self, refs: list[dict]) -> dict:
        """Отозвать «для всех» уже отправленные сообщения (кнопка «Отменить рассылку»
        после того, как часть пачки успела уйти). refs — [{"group_id","ref"}], ref —
        id сообщения; chat_id берём из group_id (это и есть MAX chat_id)."""
        deleted = 0
        failed_groups: list[str] = []
        for r in refs:
            gid, msg_id = r.get("group_id"), r.get("ref")
            if msg_id is None:
                continue
            try:
                await self.client.delete_message(int(gid), [int(msg_id)], for_me=False)
                deleted += 1
            except Exception as e:
                failed_groups.append(str(gid))
                log.warning("MAX delete %s msg=%s err: %s", gid, msg_id, e)
        return {"deleted": deleted, "failed": len(failed_groups), "failed_groups": failed_groups}

    async def list_groups(self) -> list[dict]:
        out = []
        try:
            chats = await self.client.fetch_chats()
            for c in chats:
                out.append({"group_id": str(c.id), "title": getattr(c, "title", "") or ""})
        except Exception as e:
            log.warning("MAX fetch_chats err: %s", e)
        return out

    def _my_id(self):
        """Собственный MAX user-id. ВАЖНО: pymax отдаёт Profile БЕЗ поля `id` — сам id
        лежит в `me.contact.id` (Profile = {contact, profile_options}). Раньше здесь
        читалось `me.id`, всегда None → свои сообщения не опознавались вообще."""
        try:
            me = getattr(self.client, "me", None)
            if me is None:
                return None
            uid = getattr(me, "id", None)          # на случай смены модели в pymax
            if uid is None:
                contact = getattr(me, "contact", None)
                uid = getattr(contact, "id", None) if contact is not None else None
            return uid
        except Exception:
            return None

    def _is_own(self, sender) -> bool:
        """Наше ли это сообщение (чтобы собственные рассылки не накручивали рейтинг)."""
        try:
            my_id = self._my_id()
            return my_id is not None and sender is not None and int(sender) == int(my_id)
        except Exception:
            return False

    async def own_uid(self):
        """Собственный MAX user-id аккаунта (для атрибуции автора заявки)."""
        uid = self._my_id()
        return str(uid) if uid is not None else None

    async def describe_user(self, uid) -> str:
        """Имя пользователя MAX по id — чтобы в отчёте владелец видел, КОГО подключить,
        а не голый id. Ошибки/неизвестный пользователь → пустая строка."""
        try:
            u = self.client.get_cached_user(int(uid))
            if u is None:
                u = await self.client.get_user(int(uid))
            if u is None:
                return ""
            for n in (getattr(u, "names", None) or []):
                full = (getattr(n, "name", None)
                        or " ".join(x for x in (getattr(n, "first_name", ""),
                                                getattr(n, "last_name", "")) if x))
                if full and full.strip():
                    return full.strip()
        except Exception:
            pass
        return ""

    async def history_counts(self, group_id: str, since, limit: int = 400) -> dict:
        """Сообщений по дням за период (стартовый рейтинг живых групп при подключении).
        pymax отдаёт Message.time в миллисекундах Unix."""
        import datetime as _d
        out: dict = {}
        try:
            now = _d.datetime.now(_d.timezone.utc)
            backward_ms = int(max(0, (now - since).total_seconds()) * 1000) if since else None
            res = await self.client.fetch_history(
                chat_id=int(group_id), backward=limit, backward_time=backward_ms)
            msgs = res if isinstance(res, (list, tuple)) else getattr(res, "messages", None) or []
            for m in msgs:
                ts = getattr(m, "time", None)
                if not ts:
                    continue
                d = _d.datetime.fromtimestamp(int(ts) / 1000, tz=_d.timezone.utc).date()
                out[d] = out.get(d, 0) + 1
        except Exception as e:
            log.debug("MAX история %s недоступна: %s", group_id, e)
        return out

    async def fetch_senders(self, group_id: str, since_days: int = 30,
                            limit: int = 300) -> list[dict]:
        """Уникальные авторы сообщений в чате за период (лидогенерация 06.08:
        «кто пишет в чатах спецтехники» — потенциальный клиент нашего сервиса
        рассылки, не заявка). НЕ трогает уже подключённого клиента и ничего не
        отправляет — только читает историю ЧЕРЕЗ УЖЕ ЖИВОЙ self.client (второй
        параллельный pymax-логин на тот же номер устроил бы ровно ту войну сессий,
        из-за которой мы весь день чинили автоотключения WhatsApp — здесь этого
        не происходит, т.к. используется существующее соединение).

        ОШИБКУ ЧТЕНИЯ ЧАТА (кикнули, нет прав, недоступен) НЕ глотаем молча —
        пробрасываем наверх, чтобы max_import_leads мог сказать владельцу
        «этот чат не прочитан», а не тихо показать «0 новых» как будто там
        реально никто не писал (в отличие от history_counts — там пустой
        результат безопасен, это просто рейтинг активности, а не полнота
        охвата чатов при лидогенерации)."""
        import datetime as _d
        out: dict[str, dict] = {}
        now = _d.datetime.now(_d.timezone.utc)
        since = now - _d.timedelta(days=since_days)
        backward_ms = int((now - since).total_seconds() * 1000)
        res = await self.client.fetch_history(
            chat_id=int(group_id), backward=limit, backward_time=backward_ms)
        msgs = res if isinstance(res, (list, tuple)) else getattr(res, "messages", None) or []
        for m in msgs:
            sender = getattr(m, "sender", None)
            if sender is None or self._is_own(sender):
                continue
            uid = str(sender)
            ts = getattr(m, "time", None)
            txt = (getattr(m, "text", None) or "").strip()
            row = out.get(uid)
            if row is None:
                row = out[uid] = {"uid": uid, "msg_count": 0, "sample_text": "",
                                  "last_ts": 0}
            row["msg_count"] += 1
            if ts and int(ts) > row["last_ts"]:
                row["last_ts"] = int(ts)
                if txt:
                    row["sample_text"] = txt[:300]
            elif not row["sample_text"] and txt:
                row["sample_text"] = txt[:300]
        for uid, row in out.items():
            row["name"] = await self.describe_user(uid)
        return list(out.values())

    async def create_group(self, title: str) -> dict | None:
        """Создать группу-источник в MAX. Возвращает {chat_id, invite}."""
        try:
            res = await self.client.create_group(title[:128])
            if not res:
                return None
            chat, _msg = res
            link = ""
            for attr in ("invite_link", "link", "join_link"):
                v = getattr(chat, attr, None)
                if v:
                    link = str(v)
                    break
            return {"chat_id": str(chat.id), "invite": link}
        except Exception as e:
            log.warning("MAX create_group err: %s", e)
            return None

    async def stop(self):
        """Разбор 17.08 вечером: перепутанный порядок здесь и был реальной
        причиной того, что интерактивный «Войти в MAX заново» висел 60+ секунд
        (а не 1-2, как должен) — то же самое зависание, отдельно, роняло весь
        graceful-рестарт процесса на несколько минут. client.close() на
        клиенте, застрявшем В СЕРЕДИНЕ попытки подключения (TCP/TLS хендшейк
        либо ожидание ответа API), может не возвращаться подолгу — а task.
        cancel() стоял ПОСЛЕ него и просто не успевал сработать вовремя: пока
        stop() висел на close(), фоновый retry-цикл в _run() продолжал жить
        и его же попытки продолжали идти — конкурируя за тот же номер с
        параллельно начатым интерактивным входом (отсюда и «код не пришёл»:
        MAX получал два одновременных подключения по одному номеру).

        Порядок теперь: сначала отменяем задачу (дальше ей всё равно уже
        некуда бежать), close() — с коротким таймаутом, чтобы кривое
        закрытие соединения внутри pymax не блокировало вызывающего."""
        self._stopping = True
        if self._task:
            self._task.cancel()
        try:
            await asyncio.wait_for(self.client.close(), timeout=5)
        except Exception:
            pass
        self.started = False


def has_saved_session(work_dir: str) -> bool:
    """Есть ли в session.db РЕАЛЬНО сохранённая сессия.

    🔴 РАЗБОР 18.08. Раньше движок проверял только `os.path.exists(session.db)`
    — и этого оказалось мало. Когда MAX инвалидировал токены, pymax вычистил
    записи, но САМ ФАЙЛ остался на диске (12 КБ, таблица `sessions` — 0 строк).
    Проверка «файл есть» проходила, аккаунт поднимался, pymax не находил
    сессию, объявлял «authentication required» и заказывал у MAX новую SMS —
    каждые 5 минут, по трём номерам (286 кодов клиенту).

    Пустая или битая база = сессии нет. Читаем в режиме только-чтение и
    гасим любые ошибки: неожиданный формат не должен ронять запуск движка,
    в худшем случае честно ответим «сессии нет» и попросим войти руками.
    """
    import sqlite3
    path = os.path.join(work_dir, "session.db")
    if not os.path.exists(path):
        return False
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
        try:
            row = con.execute("SELECT COUNT(*) FROM sessions").fetchone()
            return bool(row and row[0])
        finally:
            con.close()
    except Exception as e:
        log.debug("session.db (%s) не прочитан: %s", work_dir, e)
        return False


def account_work_dir(account_id: int) -> str:
    return os.path.join(str(config.DATA_DIR), "max_cache", str(account_id))
