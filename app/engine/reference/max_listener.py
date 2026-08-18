"""
MAX userbot — ловит заявки с хештегом в группе MAX и передаёт их
WhatsApp-рассыльщику (wa_sender.js) через локальный HTTP-мост.

Библиотека: maxapi-python (PyMax) — НЕОФИЦИАЛЬНЫЙ userbot для MAX.
Авторизация по номеру телефона (код подтверждения придёт при первом запуске).

Установка:  pip install -U -r requirements.txt
Запуск:     python3 max_listener.py
"""

import asyncio
import datetime
import hashlib
import json
import os
import random
import re
import time
import urllib.request

import ai_reply
import platform_bridge  # мост к платформе незакрытых заявок (no-op, если выключена в config.json)
from pymax import Client, Message, QrAuthFlow

# --- Обход бага pymax 2.1.1 при переподключении по сохранённой сессии ---
# MAX при повторном входе не присылает поле token (личность уже подтверждена
# сессией), а модель LoginResponse требует его -> ValidationError. Подставляем
# token из текущей сессии, если сервер его опустил.
from pymax.api.auth import service as _max_svc  # noqa: E402


async def _patched_mobile_login(self):  # type: ignore[no-untyped-def]
    session = self.app.session
    if session is None:
        raise RuntimeError("No session available for login")
    sync = self.app.config.sync.resolve(session.sync)
    frame = _max_svc.SyncPayload.from_sync_state(
        user_agent=self.app.config.device.user_agent,
        token=session.token,
        sync=sync,
    )
    response = await self.app.invoke(_max_svc.Opcode.LOGIN, frame.to_payload())
    if isinstance(getattr(response, "payload", None), dict):
        p = response.payload
        # MAX при переподключении не присылает token — подставляем из сессии.
        if not p.get("token"):
            p["token"] = session.token
        # Вырезаем превью сообщений из чатов (lastMessage/pinnedMessage): там бывают
        # анимоджи/стикеры, которые ломают разбор LoginResponse и валят вход в цикл.
        # Для работы бота превью не нужны (реагируем на живые входящие).
        chats = p.get("chats")
        if isinstance(chats, list):
            for ch in chats:
                if isinstance(ch, dict):
                    ch.pop("lastMessage", None)
                    ch.pop("pinnedMessage", None)
        # Чистим ВЛОЖЕНИЯ у сообщений логин-синка: новый/непарсимый тип attaches
        # валит весь вход (ValidationError for LoginResponse → крэш-луп).
        # Боту логин-синк сообщений не нужен — он реагирует на ЖИВЫЕ входящие.
        def _strip_msg(m):
            if isinstance(m, dict):
                m.pop("attaches", None)
                m.pop("attachments", None)
                m.pop("attach", None)
        msgs = p.get("messages")
        if isinstance(msgs, dict):
            for _v in msgs.values():
                if isinstance(_v, list):
                    for _m in _v:
                        _strip_msg(_m)
                else:
                    _strip_msg(_v)
        elif isinstance(msgs, list):
            for _m in msgs:
                _strip_msg(_m)
    login_response = _max_svc.require_payload_model(response, _max_svc.LoginResponse)
    await self._update_session(login_response)
    return login_response


_max_svc.AuthService.mobile_login = _patched_mobile_login


# --- Обход бага pymax при разборе входящих MAX-фреймов ---
# Иногда MAX присылает msgpack-фрейм, где ключ карты — список (или бинарь с байтом
# 0xff). pymax падает на TypeError: unhashable type: 'list' / UnicodeDecodeError,
# это всплывает в connection._recv_loop как ConnectionError и РОНЯЕТ ВСЁ соединение —
# слушатель уходит в цикл перезапусков и теряет заявки в окнах падения.
# Делаем декодер устойчивым: один непарсимый фрейм пропускаем (соединение живёт),
# а нехешируемые ключи по возможности приводим к строке, чтобы сохранить данные.
import msgpack  # noqa: E402
from pymax.protocol.tcp import payload as _max_payload  # noqa: E402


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


_orig_payload_decode = _max_payload.MsgpackPayloadCodec.decode

# Известные pymax типы вложений (AttachmentType). Любой ДРУГОЙ тип (например
# LOCATION/геолокация) не входит в дискриминируемый union модели Message →
# ValidationError (union_tag_invalid) и валит разбор фрейма ИЛИ весь логин-синк
# (крэш-луп: бот оффлайн, заявки в это время теряются). Боту вложения не нужны —
# он читает только text, поэтому непарсимые вложения просто вырезаем.
_KNOWN_ATTACH = {"PHOTO", "VIDEO", "FILE", "STICKER", "AUDIO", "CONTROL",
                 "CONTACT", "CALL", "SHARE", "INLINE_KEYBOARD"}


def _scrub_attaches(obj):
    """Рекурсивно убирает из payload вложения с НЕИЗВЕСТНЫМ типом (тип берём из
    _type/type). Работает на любой вложенности: и живое входящее сообщение, и
    messages-синк логина. Мутирует объект на месте и возвращает его."""
    if isinstance(obj, dict):
        att = obj.get("attaches")
        if isinstance(att, list):
            cleaned = []
            for a in att:
                if isinstance(a, dict):
                    t = a.get("_type", a.get("type"))
                    t = t.value if hasattr(t, "value") else t
                    if t not in _KNOWN_ATTACH:
                        continue  # пропускаем непарсимое вложение (напр. LOCATION)
                cleaned.append(a)
            obj["attaches"] = cleaned
        for v in obj.values():
            _scrub_attaches(v)
    elif isinstance(obj, list):
        for it in obj:
            _scrub_attaches(it)
    return obj


def _safe_payload_decode(self, payload_bytes):
    if not payload_bytes:
        return {}
    try:
        obj = _orig_payload_decode(self, payload_bytes)
    except Exception as exc:
        # Терпимый повтор: ключи-списки делаем хешируемыми, чтобы не падать.
        obj = None
        for _raw in (False, True):
            try:
                o = msgpack.unpackb(
                    payload_bytes,
                    raw=_raw,
                    strict_map_key=False,
                    object_pairs_hook=_hashable_pairs,
                )
                if isinstance(o, dict):
                    obj = o
                    break
            except Exception:
                continue
        if obj is None:
            try:
                _max_payload.logger.warning(
                    "пропускаю непарсимый MAX-фрейм (%s): %s", type(exc).__name__, exc
                )
            except Exception:
                pass
            return {}
    # На ЛЮБОМ успешном декоде режем вложения с неизвестным типом, чтобы pydantic
    # (Message/LoginResponse) не падал на новых типах вроде LOCATION.
    try:
        _scrub_attaches(obj)
    except Exception:
        pass
    # Параллельно учим имена id→имя из ЛЮБОГО payload (логин-синк, входящие
    # сообщения, кадры реакций). Безопасно: только дополняет _NAME_CACHE.
    try:
        fn = globals().get("_learn_names_from_payload")
        if fn:
            fn(obj)
    except Exception:
        pass
    return obj


_max_payload.MsgpackPayloadCodec.decode = _safe_payload_decode

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.environ.get("FORWARDER_CONFIG", "config.json")
CONFIG = json.load(open(os.path.join(BASE, CONFIG_FILE), encoding="utf-8"))

MAX_CFG = CONFIG["max"]
BRIDGE = CONFIG["bridge"]

PHONE = MAX_CFG["phone"]
# Список групп MAX, которые слушаем. Пусто -> режим обнаружения (печатаем id чатов).
SOURCE_CHAT_IDS = [int(x) for x in MAX_CFG.get("source_chat_ids", [])]
STRIP_KEYWORD = bool(MAX_CFG.get("strip_keyword", False))
REPORT_CHAT_ID = int(MAX_CFG["report_chat_id"]) if MAX_CFG.get("report_chat_id") else None
# Отвечать ли отчётом в РАБОЧУЮ группу заявок (реплаем менеджеру). Сейчас ВЫКЛ —
# отчёты идут ТОЛЬКО в «ТЕСТ Аркона (бот)» (REPORT_CHAT_ID), чтобы не засорять группу.
# Вернуть в группу = поставить "report_to_source_group": true в config.json.
REPORT_TO_SOURCE = bool(MAX_CFG.get("report_to_source_group", False))
# Правила маршрутизации: список {name, keywords[], group_ids[]}.
ROUTES = CONFIG.get("routes", [])
# Общие группы (универсальные «Аренда спецтехники») — добавляются к ЛЮБОЙ
# распознанной заявке, независимо от типа техники.
COMMON_GROUP_IDS = CONFIG.get("common_group_ids", [])
# Рассылка в группы MAX (через этот же аккаунт). Профильные — в route['max_group_ids'],
# общие — в max_common_group_ids (добавляются к любой заявке).
MAX_COMMON_GROUP_IDS = [int(x) for x in CONFIG.get("max_common_group_ids", [])]
MAX_DELAY_MIN = float(CONFIG.get("max_send_delay_min", 3))
MAX_DELAY_MAX = float(CONFIG.get("max_send_delay_max", 8))
BRIDGE_URL = f"http://{BRIDGE['host']}:{BRIDGE['port']}/broadcast"
# Telegram-мост (отдельный процесс tg_sender.py) и его цели.
_TG = CONFIG.get("telegram", {})
TG_BRIDGE_URL = f"http://{_TG.get('bridge_host', '127.0.0.1')}:{_TG.get('bridge_port', 8766)}/broadcast"
TG_COMMON_GROUP_IDS = CONFIG.get("tg_common_group_ids", [])
# Второй Telegram-аккаунт (+79032690060, отдельный мост 8772) + его пулы групп.
_TG2 = CONFIG.get("telegram2", {})
TG2_BRIDGE_URL = f"http://{_TG2.get('bridge_host', '127.0.0.1')}:{_TG2.get('bridge_port', 8772)}/broadcast"
TG2_COMMON_GROUP_IDS = CONFIG.get("tg2_common_group_ids", [])
# Сколько групп WhatsApp брать на одну заявку — случайно в диапазоне (для рандома).
WA_COUNT_MIN = int(CONFIG.get("wa_count_min", 12))
WA_COUNT_MAX = int(CONFIG.get("wa_count_max", 16))
SEND_COUNT = int(CONFIG.get("send_count", 4))
COMMON_SEND_COUNT = int(CONFIG.get("common_send_count", 4))
# Час ежедневной сводки (по умолчанию 22:00) — сколько заявок принято в работу и
# сколько сообщений разослано за день; уходит владельцу в REPORT_CHAT_ID.
REPORT_HOUR = int(CONFIG.get("daily_report_hour", 22))
# Второй аккаунт WhatsApp (отдельный мост) + его пулы групп.
_WA2 = CONFIG.get("whatsapp2", {})
WA2_BRIDGE_URL = f"http://{BRIDGE['host']}:{_WA2.get('bridge_port', 8767)}/broadcast"
WA2_COMMON_GROUP_IDS = CONFIG.get("wa2_common_group_ids", [])
# Третий аккаунт WhatsApp (отдельный мост 8769) + его пулы групп.
_WA3 = CONFIG.get("whatsapp3", {})
WA3_BRIDGE_URL = f"http://{BRIDGE['host']}:{_WA3.get('bridge_port', 8769)}/broadcast"
WA3_COMMON_GROUP_IDS = CONFIG.get("wa3_common_group_ids", [])

# #свободнаятехника (НАША техника освободилась) — рассылаем ТОЛЬКО в спец-чаты «свободная техника»
# (отдельные списки на аккаунт), БЕЗ типовых/общих пулов. Шлём во ВСЕ такие группы, без выборки.
FREE_GROUP_IDS = CONFIG.get("free_group_ids", [])            # WhatsApp №1
FREE_WA2_GROUP_IDS = CONFIG.get("free_wa2_group_ids", [])    # WhatsApp №2
FREE_WA3_GROUP_IDS = CONFIG.get("free_wa3_group_ids", [])    # WhatsApp №3
FREE_MAX_GROUP_IDS = [int(x) for x in CONFIG.get("free_max_group_ids", [])]
FREE_TG_GROUP_IDS = CONFIG.get("free_tg_group_ids", [])
FREE_TG2_GROUP_IDS = CONFIG.get("free_tg2_group_ids", [])      # Telegram №2

DISCOVERY = len(SOURCE_CHAT_IDS) == 0

# --- Ротация (round-robin): храним позицию по каждому пулу, чтобы заявки
# уходили в РАЗНЫЕ группы по очереди и охватывали весь список. ---
CURSORS_FILE = os.path.join(BASE, "cursors.json")


def _load_cursors():
    try:
        with open(CURSORS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


_CURSORS = _load_cursors()


def _save_cursors():
    try:
        with open(CURSORS_FILE, "w", encoding="utf-8") as f:
            json.dump(_CURSORS, f)
    except Exception:
        pass


def _rotate(pool, key, n):
    """Берёт следующие n групп из пула по кругу, сдвигает позицию."""
    if not pool:
        return []
    n = min(n, len(pool))
    start = _CURSORS.get(key, 0) % len(pool)
    picked = [pool[(start + i) % len(pool)] for i in range(n)]
    _CURSORS[key] = (start + n) % len(pool)
    return picked


# --- Фильтр "это вообще заявка?" (а не вопрос/болтовня с ключевым словом) ---
REQUIRE_SIGNALS = bool(CONFIG.get("require_request_signals", True))
# Телефон РФ: +7 / 8 / 7, затем 10 цифр в группировке 3-3-2-2 с любыми
# разделителями (пробел, дефис, скобки, точка). Главный признак заявки.
PHONE_RE = re.compile(r"(?:\+7|\b8|\b7)[\s.\-()]*\d{3}[\s.\-()]*\d{3}[\s.\-()]*\d{2}[\s.\-()]*\d{2}")
DATE_RE = re.compile(r"\b\d{1,2}[.\-/]\d{1,2}(?:[.\-/]\d{2,4})?\b")
PAY_RE = re.compile(r"(нал[\s,.]|безнал|б/н|\bбн\b|ндс|оплат|за\s?смен|за\s?час|за\s?рейс|руб)", re.IGNORECASE)
# ТРИГГЕР рассылки: тег #заявка (главный) ИЛИ авто-распознавание реальной заявки.
HASHTAG_RE = re.compile(r"#\s*заяв\w*", re.IGNORECASE)
# Тег #свободнаятехника: НАША техника освободилась — рассылаем предложение по чатам.
FREE_RE = re.compile(r"#\s*свободн\w*", re.IGNORECASE)
# Слова-ПРЕДЛОЖЕНИЯ (поставщик отдаёт технику). В авто-режиме такие не рассылаем
# (если нет явного слова-запроса). Тег #заявка их игнорирует и шлёт всё равно.
OFFER_RE = re.compile(r"(свобод|сдаю|сдам|в\s*наличии|предлага|освобожда|отдам в аренд)", re.IGNORECASE)


def has_phone(text: str) -> bool:
    return bool(PHONE_RE.search(text))


# Слова-признаки ЗАПРОСА техники (а не контакта/предложения). Контакт вида
# «+79261471778 Василий JCB 205» или «САНИ 225 ... Игорь» их НЕ содержит.
REQUEST_RE = re.compile(
    r"(требу|нужен|нужна|нужно|нужны|ищ[еу]м?|аренд|разгруз|погруз|перевоз|"
    r"достав|завтра|сегодня|смен|вид\s*работ|объект|на\s*\d{1,2})",
    re.IGNORECASE,
)


def _has_real_date(text: str) -> bool:
    """Дата ДД.ММ с валидацией диапазонов (день 1-31, месяц 1-12). Телефоны
    предварительно вырезаются, чтобы их сегменты (…84-88) не сходили за дату."""
    no_phone = PHONE_RE.sub(" ", text)
    for m in re.finditer(r"\b(\d{1,2})[.\-/](\d{1,2})(?:[.\-/]\d{2,4})?\b", no_phone):
        d, mo = int(m.group(1)), int(m.group(2))
        if 1 <= d <= 31 and 1 <= mo <= 12:
            return True
    return False


def looks_like_request(text: str) -> bool:
    """True, если сообщение похоже на реальную ЗАЯВКУ (запрос техники), а не на
    контакт/предложение поставщика.

    Один лишь телефон НЕ считается заявкой (иначе контакты вида «+7… Имя Модель»
    улетают в рассылку). Нужен ещё признак запроса:
      - слово-запрос (требуется/нужен/аренда/разгрузка/на завтра/…), ИЛИ
      - дата + условия оплаты, ИЛИ
      - телефон + (дата ИЛИ оплата).
    """
    if not REQUIRE_SIGNALS:
        return True
    if REQUEST_RE.search(text):
        return True
    has_date = _has_real_date(text)
    has_pay = bool(PAY_RE.search(text))
    if has_date and has_pay:
        return True
    if has_phone(text) and (has_date or has_pay):
        return True
    return False


def detect_types(text: str):
    """Список сработавших правил (route-словарей) без побочных эффектов/ротации.
    Матч — с начала слова (ai_reply.kw_matches), иначе заявка с адресом «ул. Центральная»
    уезжает в группы «трал», а «на экране» — в «автокран»."""
    low = text.lower()
    return [r for r in ROUTES if any(ai_reply.kw_matches(low, k) for k in r.get("keywords", []))]


def select_groups_for(routes, group_key, common_pool, prefix, target, exclude=None):
    """Выбор групп для аккаунта: СНАЧАЛА профильные (по типу) по максимуму до target,
    и только если их не хватило — ДОБОР общими. exclude — jid'ы, уже занятые другим
    аккаунтом (чтобы одна заявка не ушла в одну группу дважды)."""
    seen = set(exclude or set())
    profile: list[str] = []
    for route in routes:
        key = f"{prefix}:route:" + route.get("name", "")
        for g in _rotate(route.get(group_key, []), key, target):
            if g not in seen:
                seen.add(g)
                profile.append(g)
    groups = profile[:target]  # профильные по максимуму
    # Добор общими — только если профильных меньше target.
    if len(groups) < target and common_pool:
        for g in _rotate(common_pool, f"{prefix}:common", target - len(groups)):
            if len(groups) >= target:
                break
            if g not in seen:
                seen.add(g)
                groups.append(g)
    if routes:
        _save_cursors()
    random.shuffle(groups)  # рандомный порядок отправки (менее предсказуемо)
    return groups

# Файлы, через которые передаём код подтверждения / пароль 2FA, когда скрипт
# крутится в фоне (без интерактивного терминала). Положи код в max_code.txt —
# провайдер его подхватит и удалит файл.
CODE_FILE = os.path.join(BASE, "max_code.txt")
PASSWORD_FILE = os.path.join(BASE, "max_password.txt")
MAX_QR_PNG = os.path.join(BASE, "max_qr.png")
MAX_QR_LINK = os.path.join(BASE, "max_qr_link.txt")


class FileQrHandler:
    """Рендерит QR-ссылку MAX в картинку PNG и открывает её для сканирования."""

    async def show_qr(self, qr_link: str) -> None:
        import qrcode

        with open(MAX_QR_LINK, "w", encoding="utf-8") as f:
            f.write(qr_link)
        try:
            qrcode.make(qr_link).save(MAX_QR_PNG)
            print("\n=== QR ДЛЯ ВХОДА В MAX ===")
            print("В приложении MAX: Настройки -> сканировать QR -> наведи на картинку.")
            print("Картинка:", MAX_QR_PNG)
            try:
                os.startfile(MAX_QR_PNG)  # Windows: открыть в просмотрщике
            except Exception as e:
                print("Открой картинку вручную:", e)
        except Exception as e:
            print("Не удалось отрисовать QR в PNG:", e)
            print("QR-ссылка (вставь в любой генератор QR):", qr_link)


class FileCodeProvider:
    """Ждёт появления файла с кодом/паролем вместо ввода с клавиатуры."""

    def __init__(self, path: str, label: str) -> None:
        self.path = path
        self.label = label

    async def _wait_file(self, phone: str) -> str:
        print(f"\n>>> Нужен {self.label} для {phone}.")
        print(f">>> Запиши его в файл: {self.path}")
        while True:
            if os.path.exists(self.path):
                with open(self.path, encoding="utf-8") as f:
                    value = f.read().strip()
                try:
                    os.remove(self.path)
                except OSError:
                    pass
                if value:
                    print(f">>> {self.label} получен, продолжаю.")
                    return value
            await asyncio.sleep(2)

    async def get_code(self, phone: str) -> str:
        return await self._wait_file(phone)

    async def get_password(self, phone: str) -> str:
        return await self._wait_file(phone)


from pymax.config import ExtraConfig  # noqa: E402

client = Client(
    phone=PHONE,
    session_name="max_session.db",
    work_dir=os.path.join(BASE, "max_cache"),
    # Вход по SMS-коду (QR в MAX отключён сервером). Код кладётся в max_code.txt,
    # пароль 2FA (если MAX потребует) — в max_password.txt.
    sms_code_provider=FileCodeProvider(CODE_FILE, "код подтверждения MAX"),
    password_provider=FileCodeProvider(PASSWORD_FILE, "пароль 2FA MAX"),
    # ДЕФОЛТНЫЙ reconnect_delay=1с при обрыве сети = шторм реконнектов 1/сек →
    # антифрод MAX сбрасывает соединение и бот офлайн МИНУТАМИ (заявки теряются).
    # 20с — быстро возвращаемся, но антифрод не триггерим (боевой урок 04.07.2026).
    extra_config=ExtraConfig(reconnect=True, reconnect_delay=20.0),
)


def send_to_bridge(text: str, group_ids: list, url: str = BRIDGE_URL, bid=None):
    """Блокирующий HTTP POST к мосту-рассыльщику (WhatsApp или Telegram). Возвращает
    dict с результатом ({ok, fail, total}) или {error}. Вызывать через asyncio.to_thread.
    bid — id заявки: мост запишет РЕАЛЬНЫЙ результат в bcast_<bid>_<канал>.json для правки отчёта."""
    body = {"text": text, "group_ids": group_ids}
    if bid:
        body["bid"] = bid
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            body = resp.read().decode("utf-8")
            print("  -> мост ответил:", body)
            try:
                return json.loads(body)
            except Exception:
                return None
    except Exception as e:
        print("  !! не достучался до WhatsApp-моста:", e)
        print("     (запущен ли wa_sender.js?)")
        return {"error": str(e)}


def max_targets(routes):
    """MAX: все группы СВОЕГО типа (matched) + общие. По типу, без чужих категорий."""
    out = []
    seen = set()
    for r in routes:
        for g in r.get("max_group_ids", []):
            gi = int(g)
            if gi not in seen:
                seen.add(gi)
                out.append(gi)
    for g in MAX_COMMON_GROUP_IDS:
        if g not in seen:
            seen.add(g)
            out.append(g)
    random.shuffle(out)
    return out


async def broadcast_max(text, targets, bid=None):
    """Рассылка заявки в группы MAX через этот же аккаунт, с паузами."""
    import random
    ok = fail = 0
    for i, gid in enumerate(targets):
        try:
            await client.send_message(gid, text)
            ok += 1
            print(f"  [MAX OK]   {gid}", flush=True)
        except Exception as e:
            fail += 1
            print(f"  [MAX FAIL] {gid}: {e}", flush=True)
        if i < len(targets) - 1:
            await asyncio.sleep(MAX_DELAY_MIN + random.random() * (MAX_DELAY_MAX - MAX_DELAY_MIN))
    _bump_delivery("max", ok)   # РЕАЛЬНО отправленное в MAX (для сводки)
    if bid:                     # факт по этой заявке — для правки отчёта
        try:
            with open(_bcast_path(bid, "max"), "w", encoding="utf-8") as _f:
                json.dump({"ok": ok, "fail": fail, "total": len(targets)}, _f)
        except Exception:
            pass
    return {"ok": ok, "fail": fail, "total": len(targets)}


def tg_targets(routes):
    """Telegram: все группы СВОЕГО типа (matched) + общие. По типу, без чужих категорий."""
    out = []
    seen = set()
    for r in routes:
        for g in r.get("tg_group_ids", []):
            if g not in seen:
                seen.add(g)
                out.append(g)
    for g in TG_COMMON_GROUP_IDS:
        if g not in seen:
            seen.add(g)
            out.append(g)
    random.shuffle(out)
    return out


# --- Защита от дублей: не рассылать одну и ту же заявку повторно ---
DEDUP_WINDOW_MIN = float(CONFIG.get("dedup_window_minutes", 120))
DEDUP_FILE = os.path.join(BASE, "dedup.json")


def _load_dedup():
    try:
        with open(DEDUP_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return dict(d.get("ids", {})), dict(d.get("texts", {}))
    except Exception:
        return {}, {}


_DEDUP_IDS, _DEDUP_TEXTS = _load_dedup()


def _save_dedup():
    try:
        with open(DEDUP_FILE, "w", encoding="utf-8") as f:
            json.dump({"ids": _DEDUP_IDS, "texts": _DEDUP_TEXTS}, f)
    except Exception:
        pass


def is_duplicate(msg_id, text, use_text=True, short_window_sec=None) -> bool:
    """True, если эту заявку уже рассылали недавно. use_text=False — дедуп по id сообщения
    (для тегов: повторная отправка позже разрешена). short_window_sec — доп. КОРОТКОЕ окно
    текст-дедупа даже для тегов: ловит ДВОЙНУЮ доставку одного сообщения (MAX иногда шлёт
    двумя событиями с РАЗНЫМИ id), но осознанный повтор позже пропускает."""
    now = time.time()
    window = DEDUP_WINDOW_MIN * 60
    for store in (_DEDUP_IDS, _DEDUP_TEXTS):
        for k in [k for k, ts in store.items() if now - ts > window]:
            del store[k]
    mid = str(msg_id)
    if mid in _DEDUP_IDS:
        return True
    h = hashlib.md5(re.sub(r"\s+", " ", text.strip().lower()).encode("utf-8")).hexdigest()
    if use_text:
        if h in _DEDUP_TEXTS:
            return True
        _DEDUP_TEXTS[h] = now
    elif short_window_sec:
        if now - _DEDUP_TEXTS.get(h, 0) < short_window_sec:
            return True
        _DEDUP_TEXTS[h] = now
    _DEDUP_IDS[mid] = now
    _save_dedup()
    return False


# --- Лента последних РАЗОСЛАННЫХ ЗАЯВОК (для ИИ-агентов на WhatsApp-аккаунтах:
#     они отвечают поставщикам контактом заказчика из подходящей заявки). ---
RECENT_FILE = os.path.join(BASE, "recent_zayavki.json")


def _save_recent_request(types, text, msg_id=None, chat_id=None, manager="", sender=None):
    """Добавить разосланную заявку (тип, текст, телефон заказчика) в recent_zayavki.json.
    msg_id/chat_id — реальные id сообщения MAX; manager — имя приславшего менеджера;
    sender — id отправителя (для бэкфилла имени задним числом по _NAME_CACHE)."""
    m = PHONE_RE.search(text)
    phone = m.group(0).strip() if m else ""
    rec = {"ts": time.time(), "types": [t for t in types if t and "без типа" not in t],
           "text": text, "phone": phone, "msg_id": msg_id, "chat_id": chat_id,
           "manager": manager, "sender": sender}
    try:
        data = json.load(open(RECENT_FILE, encoding="utf-8")) if os.path.exists(RECENT_FILE) else []
    except Exception:
        data = []
    data.append(rec)
    data = data[-60:]  # храним последние 60
    try:
        json.dump(data, open(RECENT_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass


# --- Дневная статистика: сколько заявок принято в работу и сообщений разослано ---
# Считается в ЭТОМ процессе (без гонок), копится по датам в daily_stats.json.
# В REPORT_HOUR (22:00) уходит сводка владельцу. messages = сумма групп по всем
# каналам, куда заявка поставлена в рассылку (WA1/2/3 + MAX + TG1/2).
DAILY_FILE = os.path.join(BASE, "daily_stats.json")
_CH_LABELS = [("wa1", "WhatsApp №1"), ("wa2", "WhatsApp №2"), ("wa3", "WhatsApp №3"),
              ("max", "MAX"), ("tg1", "Telegram №1"), ("tg2", "Telegram №2")]


def _load_daily():
    try:
        with open(DAILY_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_daily(d):
    try:
        with open(DAILY_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
    except Exception:
        pass


# --- РЕАЛЬНЫЙ счёт доставленного (не len() очереди) ---
# Каждый мост (WA1/2/3, TG1/2) пишет свой ФАКТИЧЕСКИ отправленный ok за день в
# delivery_<key>.json; MAX пишет свой тут же. Сводка суммирует реальные числа.
_DELIVERY_KEYS = ["wa1", "wa2", "wa3", "max", "tg1", "tg2"]


def _bump_delivery(key, ok):
    """Прибавить РЕАЛЬНО отправленное за сегодня в delivery_<key>.json (пишет один процесс)."""
    if not ok:
        return
    try:
        f = os.path.join(BASE, f"delivery_{key}.json")
        try:
            d = json.load(open(f, encoding="utf-8")) or {}
        except Exception:
            d = {}
        day = datetime.datetime.now().strftime("%Y-%m-%d")
        d[day] = int(d.get(day, 0)) + int(ok)
        for k in sorted(d.keys())[:-40]:
            del d[k]
        with open(f, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
    except Exception:
        pass


def _read_deliveries(day):
    """Сколько РЕАЛЬНО отправлено за день по каждому каналу (из delivery_<key>.json)."""
    out = {}
    for k in _DELIVERY_KEYS:
        try:
            d = json.load(open(os.path.join(BASE, f"delivery_{k}.json"), encoding="utf-8"))
            out[k] = int(d.get(day, 0))
        except Exception:
            out[k] = 0
    return out


# --- Пер-заявочный отчёт: сразу «в очереди», через ~N минут ПРАВИМ на факт доставки ---
# Каждый мост пишет РЕАЛЬНЫЙ результат заявки в bcast_<bid>_<канал>.json; тут собираем и
# правим сообщение-отчёт (а если MAX правку не примет — дошлём итог отдельным сообщением).
FINALIZE_WAIT_SEC = int(CONFIG.get("finalize_wait_seconds", 720))   # 12 мин на завершение рассылки
_FINALIZE_KEYS = _CH_LABELS  # [(wa1,WhatsApp №1),...]
_MAX_EDIT_SUPPORTED = None    # None=не проверяли, True/False после первой попытки


def _bcast_path(bid, key):
    return os.path.join(BASE, f"bcast_{bid}_{key}.json")


def _read_bcast(bid, key):
    try:
        with open(_bcast_path(bid, key), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _cleanup_bcast(bid):
    for key, _ in _FINALIZE_KEYS:
        try:
            os.remove(_bcast_path(bid, key))
        except OSError:
            pass


async def _max_edit(chat_id, message_id, text) -> bool:
    """Правка MAX-сообщения сырым опкодом MSG_EDIT (в pymax метода нет). Факт правки
    проверяем через историю. True — сообщение реально изменилось."""
    global _MAX_EDIT_SUPPORTED
    if _MAX_EDIT_SUPPORTED is False:
        return False
    try:
        from pymax.protocol import Opcode
        payload = {"chatId": int(chat_id), "messageId": int(message_id),
                   "text": text, "elements": []}
        await client._app.invoke(Opcode.MSG_EDIT, payload)
    except Exception as e:
        print("[edit] MSG_EDIT не прошёл, буду досылать итог:", e, flush=True)
        _MAX_EDIT_SUPPORTED = False
        return False
    if _MAX_EDIT_SUPPORTED is True:
        return True  # уже проверяли раньше — правка работает, доверяем без перечитывания
    # ПЕРВАЯ проверка: перечитать сообщение и сравнить начало текста
    try:
        hist = await client.fetch_history(int(chat_id), backward=30)
        for h in (hist or []):
            if getattr(h, "id", None) == int(message_id):
                ok = (h.text or "").strip().startswith(text.strip()[:40])
                _MAX_EDIT_SUPPORTED = ok
                return ok
    except Exception:
        pass
    _MAX_EDIT_SUPPORTED = False
    return False


def _finalize_lines(bid, queued):
    """Строки отчёта по ФАКТУ доставки (доставлено X/Y, не дошло Z)."""
    lines = []
    for key, label in _FINALIZE_KEYS:
        meta = queued.get(key)
        if not meta or not meta.get("expect"):
            lines.append(f"{label}: —")
            continue
        r = _read_bcast(bid, key)
        if r is None:
            lines.append(f"{label}: {meta.get('queued', 0)} в очереди (нет подтверждения)")
        else:
            extra = f" (не дошло {r.get('fail', 0)})" if r.get("fail") else ""
            lines.append(f"{label}: доставлено {r.get('ok', 0)}/{r.get('total', 0)}{extra}")
    return lines


async def _finalize_report(bid, kind, names, out, queued, refs):
    """Ждёт завершения рассылки (пока все каналы отчитаются или FINALIZE_WAIT_SEC),
    затем правит отчёт РЕАЛЬНЫМИ цифрами (или досылает отдельным сообщением)."""
    expected = [k for k, _ in _FINALIZE_KEYS if queued.get(k, {}).get("expect")]
    waited = 0
    while waited < FINALIZE_WAIT_SEC:
        if all(_read_bcast(bid, k) is not None for k in expected):
            break
        await asyncio.sleep(25)
        waited += 25
    lines = _finalize_lines(bid, queued)
    head = f"✅ {kind} [{', '.join(names)}] — доставлено (факт)\n" + "\n".join(lines)
    final = f"{head}\n\n— — — текст заявки — — —\n{out}"
    for chat_id, message_id in refs:
        edited = await _max_edit(chat_id, message_id, final)
        if not edited:
            try:
                await client.send_message(int(chat_id), "🔄 Итог доставки:\n" + "\n".join(lines),
                                          reply_to=int(message_id))
            except Exception as e:
                print("[finalize] не смог дослать итог:", e, flush=True)
    _cleanup_bcast(bid)
    print(f"[finalize] заявка {bid}: отчёт обновлён по факту (ждал {waited}с)", flush=True)


def _bump_daily(kind):
    """+1 заявка (или свободная техника) за сегодня. Кол-во РАЗОСЛАННЫХ сообщений тут НЕ
    храним — берём из РЕАЛЬНЫХ счётчиков доставки (_read_deliveries) в момент отчёта."""
    try:
        d = _load_daily()
        today = datetime.datetime.now().strftime("%Y-%m-%d")
        ent = d.get(today) or {"zayavki": 0, "free": 0}
        if kind == "Заявка":
            ent["zayavki"] = ent.get("zayavki", 0) + 1
        else:
            ent["free"] = ent.get("free", 0) + 1
        d[today] = ent
        # чистка старых дней: удаляем ТОЛЬКО уже отчитанные (неотчитанные не теряем,
        # вдруг отчёт ещё не ушёл), плюс жёсткий потолок 60 дней от роста файла.
        for day in sorted(d.keys())[:-14]:
            if d[day].get("reported"):
                del d[day]
        for day in sorted(d.keys())[:-60]:
            del d[day]
        _save_daily(d)
    except Exception as e:
        print("[daily] не смог обновить статистику:", e, flush=True)


async def _send_daily_report(day, ent) -> bool:
    """Шлёт сводку за день владельцу. True — успех (можно помечать reported)."""
    by = _read_deliveries(day)                       # РЕАЛЬНО отправленное по каналам
    messages = sum(by.values())
    try:
        dt = datetime.datetime.strptime(day, "%Y-%m-%d").strftime("%d.%m.%Y")
    except Exception:
        dt = day
    lines = [
        f"📊 Итоги дня {dt}",
        f"Заявок принято в работу: {ent.get('zayavki', 0)}",
    ]
    if ent.get("free"):
        lines.append(f"Свободная техника разослана: {ent.get('free', 0)}")
    lines.append(f"Всего сообщений разослано (фактически доставлено): {messages}")
    parts = [f"{name} — {by.get(k, 0)}" for k, name in _CH_LABELS if by.get(k, 0)]
    if parts:
        lines.append("По каналам:\n" + "\n".join(parts))
    report = "\n".join(lines)
    if not REPORT_CHAT_ID:
        return False
    try:
        await client.send_message(REPORT_CHAT_ID, report)
        print(f"[daily] сводка за {day} отправлена в отчёт-чат", flush=True)
        return True
    except Exception as e:
        print("[daily] не удалось отправить сводку (повтор позже):", e, flush=True)
        return False


def _mark_reported(day):
    """Помечает день как отчитанный. Перечитывает файл, чтобы НЕ затереть заявки,
    добавленные _bump_daily во время отправки (между load и save здесь нет await)."""
    fresh = _load_daily()
    ent = fresh.get(day) or {"zayavki": 0, "free": 0, "messages": 0, "by": {}}
    ent["reported"] = True
    fresh[day] = ent
    _save_daily(fresh)


async def _daily_report_loop():
    """Раз в минуту проверяет: пора ли (>= REPORT_HOUR) слать дневную сводку.
    Катч-ап: если процесс лежал в 22:00 — добьёт пропущенные дни при первой возможности.
    reported ставится ТОЛЬКО при успешной отправке (иначе повтор через минуту)."""
    if not REPORT_CHAT_ID:
        return  # некуда слать сводку — фича выключена, не крутим пустой цикл
    while True:
        await asyncio.sleep(60)
        try:
            now = datetime.datetime.now()
            today = now.strftime("%Y-%m-%d")
            stats = _load_daily()
            # 1) пропущенные прошлые дни (процесс мог не работать в 22:00)
            for day in sorted(stats.keys()):
                if day < today and not stats[day].get("reported"):
                    if await _send_daily_report(day, stats[day]):
                        _mark_reported(day)
            # 2) сегодня — после часа отчёта, один раз
            if now.hour >= REPORT_HOUR:
                ent = stats.get(today) or {"zayavki": 0, "free": 0, "messages": 0, "by": {}}
                if not ent.get("reported"):
                    if await _send_daily_report(today, ent):
                        _mark_reported(today)
        except Exception as e:
            print("[daily] ошибка цикла сводки:", e, flush=True)


# --- ИИ-автоответчик в личке MAX (локальная модель через Ollama) ---
AI_COOLDOWN = float(CONFIG.get("ai", {}).get("max_reply_per_chat_seconds", 20))
_AI_LAST = {}


def _my_max_id():
    try:
        return getattr(getattr(client.me, "contact", None), "id", None) or 21921338
    except Exception:
        return 21921338


_NAME_CACHE = {}   # id(int) -> отображаемое имя; ОБЩИЙ для менеджеров и реакторов

def _name_from_obj(u):
    """Достаёт лучшее имя из объекта User/Name (pymax) или dict (raw payload)."""
    try:
        names = getattr(u, "names", None)
        if names:
            n = names[0]
            for f in ("first_name", "name"):
                v = getattr(n, f, None)
                if v:
                    return str(v).strip()
        if isinstance(u, dict):
            ns = u.get("names")
            if isinstance(ns, list) and ns and isinstance(ns[0], dict):
                for f in ("firstName", "first_name", "name"):
                    if ns[0].get(f):
                        return str(ns[0][f]).strip()
            for f in ("firstName", "first_name", "name", "title", "displayName"):
                if u.get(f):
                    return str(u[f]).strip()
    except Exception:
        pass
    return ""


def _cache_name(sid, name):
    if not sid or not name:
        return
    try:
        sid = int(sid)
    except Exception:
        return
    name = str(name).strip()
    if name and not _NAME_CACHE.get(sid):
        _NAME_CACHE[sid] = name


def _learn_names_from_payload(obj):
    """Рекурсивно ищет в payload пары (id+имя): contacts/users/participants,
    sender+senderName, и кладёт в общий кэш. Безопасно: только дополняет."""
    if isinstance(obj, dict):
        # типовая запись пользователя
        uid = obj.get("id") or obj.get("contactId") or obj.get("userId")
        if uid is not None:
            nm = _name_from_obj(obj)
            if nm:
                _cache_name(uid, nm)
        # пары вида {sender:..., senderName:...} в реакциях/сообщениях
        for k_id, k_nm in (("sender", "senderName"), ("from", "fromName"), ("authorId", "authorName")):
            if k_id in obj and obj.get(k_nm):
                _cache_name(obj.get(k_id), obj.get(k_nm))
        for v in obj.values():
            _learn_names_from_payload(v)
    elif isinstance(obj, list):
        for it in obj:
            _learn_names_from_payload(it)


async def _resolve_name(sid):
    """Имя по id отправителя MAX. Кэш → users-сервис pymax → users API запрос."""
    if not sid:
        return ""
    try:
        sid = int(sid)
    except Exception:
        return ""
    if sid in _NAME_CACHE:
        return _NAME_CACHE[sid]
    # 1) кэш контактов pymax (заполняется на логине из chats/participants)
    try:
        u = client._app.users.get(sid)
        nm = _name_from_obj(u) if u else ""
        if nm:
            _NAME_CACHE[sid] = nm
            return nm
    except Exception:
        pass
    # 2) спросить у MAX (CONTACT_INFO). ВАЖНО: users-сервис живёт в client._app.api
    #    (ApiFacade), а НЕ client.api — с неверным путём имя молча не резолвилось никогда.
    try:
        u = await client._app.api.users.get_user(sid)
        nm = _name_from_obj(u) if u else ""
        if nm:
            _NAME_CACHE[sid] = nm
            return nm
    except Exception as e:
        print("  !! _resolve_name:", e, flush=True)
    _NAME_CACHE[sid] = ""
    return ""


# Старое имя — алиас, чтобы остальной код не ломать.
_MANAGER_CACHE = _NAME_CACHE
async def _resolve_manager(sender):
    return await _resolve_name(sender)


async def _warm_names():
    """ПРОГРЕВ кэша имён на старте: батчем CONTACT_INFO по всем участникам чата заявок.
    Без этого имя менеджера резолвится лениво по одному и часто пусто (баг «имена криво
    вытаскиваются»): app.users у pymax хранит только СВОЙ профиль, в Chat.participants
    имён нет. Лог покажет, отдаёт ли CONTACT_INFO имена вообще."""
    try:
        for ch in (client.chats or []):
            if getattr(ch, "id", None) not in SOURCE_CHAT_IDS:
                continue
            ids = [int(x) for x in (getattr(ch, "participants", None) or {}).keys()]
            if not ids:
                continue
            got = 0
            for i in range(0, len(ids), 50):     # батчами по 50, чтобы не злить сервер
                try:
                    users = await client._app.api.users.get_users(ids[i:i + 50])
                except Exception as e:
                    print(f"[names] get_users батч не прошёл: {e}", flush=True)
                    continue
                for u in (users or []):
                    nm = _name_from_obj(u)
                    if nm:
                        _cache_name(getattr(u, "id", None), nm)
                        got += 1
                    else:
                        # диагностика: как выглядит юзер без имени (обрезанно)
                        print(f"[names] пустое имя у id={getattr(u, 'id', '?')}: {repr(u)[:160]}", flush=True)
            print(f"[names] прогрев: участников {len(ids)}, имён выучено {got}", flush=True)
        # дозаполняем имена в recent_zayavki.json задним числом (backfill перепушит на доску)
        try:
            data = json.load(open(RECENT_FILE, encoding="utf-8"))
            fixed = 0
            for z in data:
                if not z.get("manager") and z.get("sender") and int(z["sender"]) in _NAME_CACHE:
                    nm = _NAME_CACHE[int(z["sender"])]
                    if nm:
                        z["manager"] = nm
                        fixed += 1
            if fixed:
                json.dump(data, open(RECENT_FILE, "w", encoding="utf-8"), ensure_ascii=False)
                print(f"[names] дозаполнил имя менеджера в {fixed} свежих заявках", flush=True)
        except Exception:
            pass
    except Exception as e:
        print("[names] прогрев не удался:", e, flush=True)


async def handle_max_ai(msg, text):
    chat_id = msg.chat_id
    now = time.time()
    if now - _AI_LAST.get(chat_id, 0) < AI_COOLDOWN:
        return  # недавно уже отвечали в этот чат
    # НЕ ведём диалог: подбираем заявку и отдаём контакт менеджера из неё (как на WhatsApp).
    try:
        reply = await asyncio.to_thread(ai_reply.connector_reply, text)
    except Exception as e:
        print("[ai-max] ошибка подбора заявки:", e, flush=True)
        return
    if not reply:
        return  # молчим — кулдаун НЕ трогаем, иначе «привет» глушил бы следующее «есть кран»
    # Не долбим одного человека одним и тем же текстом (окно ai.repeat_same_reply_hours).
    if not await asyncio.to_thread(ai_reply.should_send_reply, "max", chat_id, reply):
        print(f"[ai-max] тот же ответ уже отправляли в {chat_id} — молчу", flush=True)
        return
    _AI_LAST[chat_id] = now
    try:
        await client.send_message(chat_id, reply)
    except Exception as e:
        print("[ai-max] не удалось отправить ответ:", e, flush=True)
        return
    print(f"[ai-max] ответил в {chat_id}: {reply[:60]!r}", flush=True)
    if REPORT_CHAT_ID:
        try:
            await client.send_message(
                REPORT_CHAT_ID,
                f"🤖 MAX-автоответ (chat {chat_id})\nВходящее: {text[:150]}\nОтвет: {reply}",
            )
        except Exception:
            pass


@client.on_message()
async def on_message(msg: Message, _client=None) -> None:
    text = msg.text or ""

    # Режим обнаружения: просто печатаем id входящих чатов, чтобы найти нужный.
    if DISCOVERY:
        print(f"[discovery] chat_id={msg.chat_id}  sender={msg.sender}  text={text[:60]!r}")
        return

    # ИИ-автоответ В ЛИЧКЕ MAX: chat_id > 0 (диалог), не своё сообщение, не сервис.
    if (
        ai_reply.ai_enabled()
        and msg.chat_id > 0
        and msg.chat_id not in ai_reply.EXCLUDE_MAX
        and msg.sender != _my_max_id()
        and text.strip()
    ):
        asyncio.create_task(handle_max_ai(msg, text))  # фоном, чтобы не блокировать заявки
        return

    in_src = msg.chat_id in SOURCE_CHAT_IDS
    if not in_src:
        return  # не из чата-источника
    if msg.sender == _my_max_id():
        return  # не реагируем на свои же сообщения (наши отчёты в группе)
    # Диагностика: логируем КАЖДОЕ чужое сообщение из чата заявок — чтобы при «бот не
    # разослал» сразу видеть, дошло ли событие вообще и почему отфильтровано.
    print(f"[src] id={msg.id} sender={msg.sender} text={text[:60]!r}", flush=True)

    # ТРИГГЕР: рассылаем ТОЛЬКО помеченные сообщения — тег #заявка (запрос техники)
    # или #свободнаятехника (наша свободная техника). Без тега — НЕ рассылаем
    # (авто-распознавание по телефону отключено: только явная команда менеджера).
    tagged_z = bool(HASHTAG_RE.search(text))
    tagged_free = bool(FREE_RE.search(text))
    if not (tagged_z or tagged_free):
        print("  [src] без тега #заявка/#свободнаятехника — пропускаю", flush=True)
        return

    kind = "Свободная техника" if (tagged_free and not tagged_z) else "Заявка"
    matched = detect_types(text)  # тип нужен только для МАРШРУТИЗАЦИИ (профиль/общие)
    names = [r.get("name", "") for r in matched] or ["без типа → общие"]
    label = "#свободнаятехника" if (tagged_free and not tagged_z) else "#заявка"
    print(f"[{label}] тип={[r.get('name') for r in matched]} text={text[:60]!r}", flush=True)

    # Текст для рассылки — без служебных тегов (клиентам они не нужны).
    out = FREE_RE.sub("", HASHTAG_RE.sub("", text))
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()

    # Дедуп только по id сообщения: тег — явная команда менеджера, тот же текст
    # можно слать повторно (новое сообщение = новый id).
    if is_duplicate(msg.id, out, use_text=False, short_window_sec=180):
        print(f"[dup] уже рассылали недавно (двойная доставка?), пропускаю: {out[:50]!r}", flush=True)
        return

    # имя менеджера, приславшего заявку (для отображения «Манипулятор — Даня»)
    manager = await _resolve_manager(msg.sender)

    # --- Платформа незакрытых заявок (дашборд): показать заявку у всех на экране.
    #     Закрытие = реакция-галочка в чате (её ловит platform_bridge опросом реакций).
    platform_bridge.push_request(msg, out, kind, names, manager)

    is_free = kind == "Свободная техника"
    if is_free:
        # #свободнаятехника → ТОЛЬКО спец-чаты «свободная техника», во ВСЕ (без выборки, без типа/общих).
        # Дедуп между аккаунтами: группу, где уже шлёт №1, не дублируем с №2/№3.
        groups_a = list(FREE_GROUP_IDS)
        _used = set(groups_a)
        groups_b = [g for g in FREE_WA2_GROUP_IDS if g not in _used]
        _used |= set(groups_b)
        groups_c = [g for g in FREE_WA3_GROUP_IDS if g not in _used]
    else:
        # Аккаунт №1 -> набор A; аккаунт №2 -> набор B (без групп, уже занятых №1) —
        # так одна заявка не уходит в одну и ту же группу дважды.
        wa_target = random.randint(WA_COUNT_MIN, WA_COUNT_MAX)  # 12-16 для рандома
        groups_a = select_groups_for(matched, "group_ids", COMMON_GROUP_IDS, "wa1", wa_target)
        groups_b = select_groups_for(matched, "wa2_group_ids", WA2_COMMON_GROUP_IDS, "wa2", wa_target, exclude=set(groups_a))
        groups_c = select_groups_for(matched, "wa3_group_ids", WA3_COMMON_GROUP_IDS, "wa3", wa_target, exclude=set(groups_a) | set(groups_b))
    print(
        f"{kind} [{', '.join(names)}]: WA1={len(groups_a)}, WA2={len(groups_b)}, WA3={len(groups_c)} групп ({len(out)} симв.)",
        flush=True,
    )
    # bid = id заявки: мосты пишут по нему РЕАЛЬНЫЙ результат (bcast_<bid>_*.json) для правки отчёта.
    bid = str(msg.id)
    # Мосты отвечают мгновенно и рассылают в фоне (fire-and-forget).
    result = await asyncio.to_thread(send_to_bridge, out, groups_a, BRIDGE_URL, bid) if groups_a else None
    result2 = await asyncio.to_thread(send_to_bridge, out, groups_b, WA2_BRIDGE_URL, bid) if groups_b else None
    result3 = await asyncio.to_thread(send_to_bridge, out, groups_c, WA3_BRIDGE_URL, bid) if groups_c else None
    tg = FREE_TG_GROUP_IDS if is_free else tg_targets(matched)
    tg_result = await asyncio.to_thread(send_to_bridge, out, tg, TG_BRIDGE_URL, bid) if tg else None
    # TG2 — большой пул (профиль+общие). Чтобы НЕ забанили личный аккаунт за спам,
    # шлём ограниченную выборку 18-22/заявку с ротацией (профиль в приоритете, общие добором).
    if is_free:
        tg2 = FREE_TG2_GROUP_IDS
    else:
        tg2_target = random.randint(WA_COUNT_MIN, WA_COUNT_MAX)
        tg2 = select_groups_for(matched, "tg2_group_ids", TG2_COMMON_GROUP_IDS, "tg2", tg2_target)
    tg2_result = await asyncio.to_thread(send_to_bridge, out, tg2, TG2_BRIDGE_URL, bid) if tg2 else None
    # MAX — в этом же процессе, в фоне (чтобы не блокировать).
    mx = FREE_MAX_GROUP_IDS if is_free else max_targets(matched)
    if mx:
        asyncio.create_task(broadcast_max(out, mx, bid))

    # Дневная статистика (для сводки в 22:00): +1 заявка/свободная + кол-во сообщений по каналам.
    _bump_daily(kind)   # +1 заявка; РЕАЛЬНЫЕ отправки считают сами мосты (delivery_*.json)

    # Запоминаем разосланную ЗАЯВКУ (запрос техники) для ИИ-агентов на WhatsApp:
    # они отвечают поставщикам контактом заказчика из подходящей заявки.
    if kind == "Заявка":
        try:
            _save_recent_request(names, out, msg.id, msg.chat_id, manager, msg.sender)
        except Exception as e:
            print("  !! recent_zayavki:", e)

    # --- Отчёт о рассылке (тот же, что приходит владельцу) ---
    def _line(label, res, n, dash="—"):
        if res and "error" in res:
            return f"⚠️ {label}: не удалось ({res['error']})"
        if res:
            return f"{label}: {res.get('total', n)} групп (в очереди)"
        return f"{label}: {dash}"
    # WA2/WA3 не привязаны -> мост недоступен: показываем прочерк, а не ошибку.
    wa2_offline = (not groups_b) or (result2 and "error" in result2)
    wa2_line = "WhatsApp №2: —" if wa2_offline else _line("WhatsApp №2", result2, len(groups_b))
    wa3_offline = (not groups_c) or (result3 and "error" in result3)
    wa3_line = "WhatsApp №3: —" if wa3_offline else _line("WhatsApp №3", result3, len(groups_c))
    tg2_offline = (not tg2) or (tg2_result and "error" in tg2_result)
    tg2_line = "Telegram №2: —" if tg2_offline else _line("Telegram №2", tg2_result, len(tg2))
    lines = [
        _line("WhatsApp №1", result, len(groups_a)),
        wa2_line,
        wa3_line,
        f"MAX: {len(mx)} групп (в очереди)" if mx else "MAX: —",
        _line("Telegram №1", tg_result, len(tg)),
        tg2_line,
    ]
    head = f"✅ {kind} [{', '.join(names)}] поставлена в рассылку\n" + "\n".join(lines)
    report = f"{head}\n\n— — — текст заявки — — —\n{out}"

    # 1) Владельцу — отдельный чат-отчёт (если задан report_chat_id). Запоминаем сообщение,
    #    чтобы позже ПРАВИТЬ его на факт доставки.
    refs = []
    if REPORT_CHAT_ID:
        try:
            m_owner = await client.send_message(REPORT_CHAT_ID, report)
            if m_owner is not None and getattr(m_owner, "id", None):
                refs.append((REPORT_CHAT_ID, m_owner.id))
        except Exception as e:
            print("  !! не удалось отправить чат-отчёт:", e)
    # 2) ОТВЕТ в рабочей группе заявок — ТОЛЬКО если явно включено в конфиге.
    #    Сейчас отчёт идёт только в «ТЕСТ Аркона (бот)», группу менеджеров не трогаем.
    if REPORT_TO_SOURCE:
        try:
            m_grp = await client.send_message(msg.chat_id, report, reply_to=msg.id)
            if m_grp is not None and getattr(m_grp, "id", None):
                refs.append((msg.chat_id, m_grp.id))
        except Exception as e:
            print("  !! не удалось ответить в группе заявок:", e)

    # 3) Через ~N минут (когда рассылка реально завершилась) правим отчёт на ФАКТ доставки.
    queued = {
        "wa1": {"queued": len(groups_a), "expect": bool(groups_a) and not (result and "error" in result)},
        "wa2": {"queued": len(groups_b), "expect": (not wa2_offline)},
        "wa3": {"queued": len(groups_c), "expect": (not wa3_offline)},
        "tg1": {"queued": len(tg), "expect": bool(tg) and not (tg_result and "error" in tg_result)},
        "tg2": {"queued": len(tg2), "expect": (not tg2_offline)},
        "max": {"queued": len(mx), "expect": bool(mx)},
    }
    if refs:
        asyncio.create_task(_finalize_report(bid, kind, names, out, queued, refs))


@client.on_message_edit()
async def on_message_edited(msg: Message, _client=None) -> None:
    """Менеджеры часто добавляют #заявка в УЖЕ отправленное сообщение редактированием —
    событие MESSAGE_EDIT, обычный on_message его не видит → заявка молча терялась.
    Обрабатываем правку как новое входящее: is_duplicate по msg.id не даст разослать
    повторно то, что уже рассылалось (правка текста после рассылки = пропуск)."""
    if msg.chat_id not in SOURCE_CHAT_IDS:
        return
    print(f"[src-edit] id={msg.id} отредактировано — проверяю тег", flush=True)
    await on_message(msg, _client)


def _rerank_pools_from_master():
    """Пересобрать WhatsApp-пулы из мастер-списка (config.full_backup.json) по активности:
    активные вперёд, мёртвые (0 сообщений) убрать. Пишет config.json. Возвращает текст-отчёт."""
    master_path = os.path.join(BASE, "config.full_backup.json")
    if not os.path.exists(master_path):
        return None
    master = json.load(open(master_path, encoding="utf-8"))

    def _load(p):
        try:
            return json.load(open(os.path.join(BASE, p), encoding="utf-8"))
        except Exception:
            return {}

    a1 = _load("activity_wa_auth.json")
    a2 = _load("activity_wa_auth2.json")
    a3 = _load("activity_wa_auth3.json")

    def cnt(d, g):
        return (d.get(g, {}) or {}).get("count", 0)

    def rank(groups, act):
        return [g for g in sorted(groups, key=lambda g: cnt(act, g), reverse=True) if cnt(act, g) > 0]

    cfg = json.load(open(os.path.join(BASE, "config.json"), encoding="utf-8"))
    mroutes = {r["name"]: r for r in master.get("routes", [])}
    for r in cfg.get("routes", []):
        m = mroutes.get(r["name"], {})
        r["group_ids"] = rank(m.get("group_ids", r.get("group_ids", [])), a1)
        r["wa2_group_ids"] = rank(m.get("wa2_group_ids", r.get("wa2_group_ids", [])), a2)
        r["wa3_group_ids"] = rank(m.get("wa3_group_ids", r.get("wa3_group_ids", [])), a3)
    cfg["common_group_ids"] = rank(master.get("common_group_ids", cfg.get("common_group_ids", [])), a1)
    cfg["wa2_common_group_ids"] = rank(master.get("wa2_common_group_ids", cfg.get("wa2_common_group_ids", [])), a2)
    cfg["wa3_common_group_ids"] = rank(master.get("wa3_common_group_ids", cfg.get("wa3_common_group_ids", [])), a3)
    # Запись с гарантированным сбросом на диск: дальше идёт os._exit(0), который НЕ
    # флашит буферы Python — без явного flush+fsync config.json может остаться обрезанным.
    cfg_path = os.path.join(BASE, "config.json")
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    return "пулы пересобраны по активности"


async def _daily_rerank_loop():
    """Раз в сутки (~05:00) переранжирует пулы по активности и перезапускается."""
    while True:
        now = datetime.datetime.now()
        target = now.replace(hour=5, minute=0, second=0, microsecond=0)
        if target <= now:
            target += datetime.timedelta(days=1)
        await asyncio.sleep(max(60, (target - now).total_seconds()))
        try:
            res = await asyncio.to_thread(_rerank_pools_from_master)
            print(f"[rerank] суточное переранжирование: {res}", flush=True)
            if res:
                os._exit(0)  # .bat поднимет заново с обновлённым config.json
        except Exception as e:
            print("[rerank] ошибка:", e, flush=True)


HEARTBEAT_FILE = os.path.join(BASE, "heartbeat_max.txt")


async def _heartbeat_loop():
    """Пульс живости event-loop: пишем метку каждые 30с. Внешний сторож (forwarder_watchdog.vbs)
    убивает процесс, если метка протухла >3 мин — значит процесс ЖИВ по PID, но asyncio-цикл
    ВСТАЛ (боевой случай 07.07: receive loop умер с ConnectionAbortedError, весь цикл завис,
    health-loop умер вместе с ним, бот 2 часа висел зомби и терял заявки)."""
    while True:
        try:
            with open(HEARTBEAT_FILE, "w") as f:
                f.write(str(int(time.time())))
        except Exception:
            pass
        await asyncio.sleep(30)


async def _health_loop():
    """Сторож соединения MAX: раз в 5 мин проверяет связь лёгким запросом.
    Если не отвечает 2 раза подряд (тихий обрыв при живом процессе) — перезапуск."""
    fails = 0
    while True:
        await asyncio.sleep(300)
        try:
            await asyncio.wait_for(client.fetch_chats(), timeout=30)
            fails = 0
        except (asyncio.TimeoutError, ConnectionError, EOFError, OSError) as e:
            # РЕАЛЬНЫЙ обрыв связи (нет ответа/сеть упала) — считаем, при 2 подряд перезапуск.
            fails += 1
            print(f"[health] MAX не отвечает ({fails}/2): {type(e).__name__}: {e}", flush=True)
            if fails >= 2:
                print("[health] соединение мертво — перезапуск процесса (.bat поднимет заново)", flush=True)
                os._exit(1)
        except Exception as e:
            # Сервер ОТВЕТИЛ, но pymax не распарсил ответ (напр. «N validation errors for Chat»).
            # Связь ЖИВА — это НЕ повод перезапускаться. Сбрасываем счётчик.
            fails = 0
            print(f"[health] fetch_chats не распарсился, но связь жива (игнор): {type(e).__name__}", flush=True)


@client.on_start()
async def on_start(_client=None) -> None:
    print("MAX userbot запущен.")
    asyncio.create_task(_heartbeat_loop())
    if not DISCOVERY:
        asyncio.create_task(_health_loop())
        asyncio.create_task(_warm_names())   # прогрев имён менеджеров (батч CONTACT_INFO)
        asyncio.create_task(_daily_rerank_loop())
        asyncio.create_task(_daily_report_loop())  # сводка дня в REPORT_HOUR (22:00)
        platform_bridge.start(client)  # фоновый опрос реакций + react-back (no-op, если платформа выключена)
    try:
        me = client.me
        if me is not None:
            print(f"Мой профиль id: {getattr(me, 'id', me)}")
    except Exception:
        pass

    if DISCOVERY:
        print("\n=== РЕЖИМ ОБНАРУЖЕНИЯ (source_chat_ids пуст) ===")
        print("Найди нужную группу ниже, впиши её id в config.json -> max.source_chat_ids,")
        print("затем перезапусти скрипт.\n")
        try:
            chats = await client.fetch_chats()
            for c in chats:
                print(f"{c.id}  |  {c.title}")
        except Exception as e:
            print("Не удалось получить список чатов:", e)
            print("Тогда просто напиши что-нибудь в нужной группе — её id появится в логе.")
    else:
        print(f"Слежу за чатами {SOURCE_CHAT_IDS}. WhatsApp: {WA_COUNT_MIN}-{WA_COUNT_MAX} групп/заявку (профильные в приоритете, общие добором).")
        for r in ROUTES:
            print(f"  правило '{r.get('name')}': слова {r.get('keywords')} -> пул {len(r.get('group_ids', []))} групп")
        print(f"  общие: пул {len(COMMON_GROUP_IDS)} групп (добавляются к каждой заявке)")
        # Выгружаем актуальный список своих чатов MAX в файл (для подбора целей рассылки в MAX).
        try:
            chats = await client.fetch_chats()
            with open(os.path.join(BASE, "max_chats_dump.txt"), "w", encoding="utf-8") as f:
                for c in chats:
                    f.write(f"{c.id}  |  {c.title}\n")
            print(f"Список чатов MAX выгружен в max_chats_dump.txt ({len(chats)} шт.)")
        except Exception as e:
            print("Не удалось выгрузить список чатов MAX:", e)


async def main() -> None:
    await client.start()


if __name__ == "__main__":
    # Свежий пульс сразу при старте — чтобы сторож не убил процесс за «протухший»
    # heartbeat прошлого запуска, пока идёт логин в MAX.
    try:
        with open(HEARTBEAT_FILE, "w") as _f:
            _f.write(str(int(time.time())))
    except Exception:
        pass
    asyncio.run(main())
