"""
Локальный ИИ-ответчик через Ollama (бесплатно, без токенов/ключей).
Используется и max_listener.py, и tg_sender.py.

Выключатель: создать файл ai_off.flag в папке проекта — ИИ мгновенно перестанет
отвечать (перезапуск не нужен).
"""
import json
import os
import re
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
_FULL_CFG = json.load(open(os.path.join(BASE, "config.json"), encoding="utf-8"))
_CFG = _FULL_CFG.get("ai", {})
_ROUTES = _FULL_CFG.get("routes", [])
RECENT_FILE = os.path.join(BASE, "recent_zayavki.json")

import hashlib
import time

ENABLED = bool(_CFG.get("enabled", False))
MODEL = _CFG.get("model", "qwen3:8b")
OLLAMA_URL = _CFG.get("ollama_url", "http://localhost:11434/api/chat")
SYSTEM_PROMPT = _CFG.get("system_prompt", "")
HISTORY_LIMIT = int(_CFG.get("history_limit", 6))
EXCLUDE_MAX = set(int(x) for x in _CFG.get("exclude_max_chat_ids", []))
OFF_FLAG = os.path.join(BASE, "ai_off.flag")
SOFT_WORDS = [str(w).lower() for w in (_CFG.get("soft_words") or [])]
# Один и тот же ответ одному и тому же собеседнику — не чаще раза в N часов.
REPEAT_HOURS = float(_CFG.get("repeat_same_reply_hours", 24))


def ai_enabled() -> bool:
    """ИИ включён в конфиге И нет файла-выключателя ai_off.flag."""
    return ENABLED and not os.path.exists(OFF_FLAG)


def generate_reply(incoming_text: str, history=None) -> str:
    """Сгенерировать ответ локальной моделью. history — список {role, content}
    (предыдущие сообщения диалога, старые->новые). Блокирующий вызов — звать через to_thread."""
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    for h in (history or [])[-HISTORY_LIMIT:]:
        messages.append(h)
    messages.append({"role": "user", "content": incoming_text})
    payload = {"model": MODEL, "stream": False, "think": False, "messages": messages}
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        OLLAMA_URL, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=240) as resp:
        r = json.loads(resp.read().decode("utf-8"))
    reply = (r.get("message", {}) or {}).get("content", "") or ""
    # На всякий случай убираем возможные теги размышлений.
    reply = re.sub(r"<think>.*?</think>", "", reply, flags=re.S).strip()
    # Модель сказала, что сообщение не про аренду техники -> не отвечаем.
    if re.sub(r"[^A-Za-zА-Яа-я]", "", reply).upper() == "SKIP":
        return ""
    return reply


# === КОННЕКТОР (НЕ диалог): отдаём телефон менеджера из подходящей заявки ===
# Зеркало WhatsApp-агента (wa_sender.js handleSupplierDM): ИИ только ВЫБИРАЕТ заявку,
# ответ — фикс-текст с ДОСЛОВНЫМ телефоном из заявки. Никакой переписки/уточнений/цен.
PHONE_RE = re.compile(r"(?:\+7|\b8|\b7)[\s.\-()]*\d{3}[\s.\-()]*\d{3}[\s.\-()]*\d{2}[\s.\-()]*\d{2}")


def _replies_path(label: str) -> str:
    """Свой файл на канал (max/tg1/…): каждый пишет ТОЛЬКО свой — гонок между процессами нет."""
    safe = re.sub(r"[^a-z0-9_]", "", str(label).lower()) or "x"
    return os.path.join(BASE, f"ai_replies_{safe}.json")


def should_send_reply(label: str, chat_key, reply: str) -> bool:
    """False, если ТОЧНО ТАКОЙ ЖЕ ответ уже уходил этому собеседнику меньше REPEAT_HOURS назад.
    Иначе True и запоминаем отправку. Состояние на диске — переживает перезапуск процесса
    (иначе после каждого рестарта человек получал бы тот же текст заново)."""
    path = _replies_path(label)
    try:
        state = json.load(open(path, encoding="utf-8")) or {}
    except Exception:
        state = {}
    key = str(chat_key)
    digest = hashlib.md5(reply.strip().encode("utf-8")).hexdigest()[:12]
    now = time.time()
    prev = state.get(key) or {}
    if prev.get("hash") == digest and (now - float(prev.get("ts", 0))) < REPEAT_HOURS * 3600:
        return False
    state[key] = {"hash": digest, "ts": now}
    # Чистим протухшее, чтобы файл не пух (окно повтора уже прошло — записи бесполезны).
    cutoff = now - REPEAT_HOURS * 3600
    state = {k: v for k, v in state.items() if float((v or {}).get("ts", 0)) >= cutoff}
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
    except Exception:
        pass
    return True


def _load_recent():
    try:
        return json.load(open(RECENT_FILE, encoding="utf-8")) or []
    except Exception:
        return []


_KW_CACHE: dict = {}


def kw_matches(low: str, keyword) -> bool:
    """Ключевое слово ищем С НАЧАЛА СЛОВА, а не подстрокой: иначе «трал» ловится
    в «ценТРАЛьный»/«нейТРАЛьный», а «кран» — в «эКРАН». Окончания при этом ловятся
    («трал» → «тралы», «трала»), потому что ограничиваем только левую границу."""
    rx = _KW_CACHE.get(keyword)
    if rx is None:
        rx = re.compile(r"(?<![а-яёa-z0-9])" + re.escape(str(keyword).lower()))
        _KW_CACHE[keyword] = rx
    return bool(rx.search(low))


def _detect_types(low):
    return [r.get("name") for r in _ROUTES
            if any(kw_matches(low, k) for k in (r.get("keywords") or []))]


def _zayavka_summary(text_raw, phone):
    """Короткая сводка заявки БЕЗ телефона (телефон даём отдельной строкой)."""
    s = str(text_raw or "")
    if phone:
        s = s.replace(phone, " ")
    s = PHONE_RE.sub(" ", s)
    s = re.sub(r"\s*\n+\s*", ", ", s)
    s = re.sub(r"\s{2,}", " ", s)
    s = re.sub(r"(,\s*)+", ", ", s).strip(" ,")
    return (s[:158].strip() + "…") if len(s) > 160 else s


def _ollama_pick(user_text, recent):
    """Ollama ВЫБИРАЕТ номер подходящей заявки или SKIP. Возвращает строку (число/SKIP)."""
    items = []
    for i, z in enumerate(recent):
        types = "/".join(z.get("types") or []) or "без типа"
        txt = re.sub(r"\s+", " ", str(z.get("text", "")))[:160]
        items.append(f"{i + 1}. [{types}] {txt}")
    system = (
        "Ты — ассистент компании Аркона (аренда спецтехники). В ЛИЧКУ пишут ПОСТАВЩИКИ "
        "техники в ответ на нашу рассылку заявок.\n"
        "Дан список открытых заявок и одно сообщение. Если человек упоминает технику из заявки "
        "ИЛИ спрашивает по ней (даже коротко: «нашли кран?», «ещё актуально?», «есть экскаватор», "
        "«по самосвалу», «10/5 могу взять») — это поставщик → ответь ТОЛЬКО номером самой "
        "подходящей заявки (например: 2).\n"
        "Ответь SKIP ТОЛЬКО если сообщение ВООБЩЕ не про предоставление техники "
        "(привет/спасибо/болтовня/реклама/спам). Только число или SKIP, без пояснений.\n\n"
        "Открытые заявки:\n" + "\n".join(items)
    )
    payload = {"model": MODEL, "stream": False, "think": False,
               "messages": [{"role": "system", "content": system},
                            {"role": "user", "content": user_text}]}
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        OLLAMA_URL, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        r = json.loads(resp.read().decode("utf-8"))
    out = (r.get("message", {}) or {}).get("content", "") or ""
    return re.sub(r"<think>.*?</think>", "", out, flags=re.S).strip()


# Ответ, когда тип техники распознан, но свежей заявки под него не нашлось: человеку
# рассылка уже приходила, номер менеджера есть в самой заявке — отправляем к нему.
GENERIC_REPLY = (
    "Здравствуйте! 🙌\n"
    "Наберите, пожалуйста, по номеру, указанному в заявке — менеджер ответит напрямую."
)


def soft_hit(low: str) -> bool:
    """Мягкий триггер: тип техники не назван, но человек явно пишет по нашему делу
    («сколько за смену?», «прайс есть?», «что по заявке»). Такому отвечаем общим
    текстом — пусть наберёт менеджера по номеру из заявки. Список — ai.soft_words
    в config.json, правится без кода."""
    return any(kw_matches(low, w) for w in SOFT_WORDS)


def connector_reply(incoming_text: str) -> str:
    """НЕ ведёт диалог. Сработало ключевое слово (тип техники ИЛИ мягкое слово по нашей
    теме) → отправляем человека к менеджеру: телефон из подходящей свежей заявки, а если
    такой не нашлось — общий текст «наберите по номеру из заявки». Иначе '' (молчим)."""
    clean = (incoming_text or "").strip()
    if len(re.sub(r"[^A-Za-zА-Яа-я]", "", clean)) < 4:
        return ""  # слишком коротко (ок/да/+)
    low = clean.lower()
    # Триггер (без нейросети: Ollama грузит систему) — тип техники или мягкое слово.
    # Предложение это или запрос — не различаем: и тем и другим ответ один: звонить менеджеру.
    types = _detect_types(low)
    if not types:
        return GENERIC_REPLY if soft_hit(low) else ""
    match = None
    for z in reversed([z for z in _load_recent() if z and z.get("phone")]):
        if z.get("types") and any(t in types for t in z["types"]):
            match = z
            break
    if not match:
        return GENERIC_REPLY
    return (
        "Здравствуйте! 🙌\n"
        f"Наберите, пожалуйста, напрямую менеджеру по этой заявке: {match['phone']}\n\n"
        "Заявка: " + _zayavka_summary(match.get("text", ""), match["phone"])
    )
