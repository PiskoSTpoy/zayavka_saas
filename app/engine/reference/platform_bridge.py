# -*- coding: utf-8 -*-
"""
Мост форвардера → платформа незакрытых заявок (дашборд ARKONA).

Подключается к УЖЕ работающему max_listener (та же сессия MAX, тот же чат).
НИЧЕГО не ломает: если платформа выключена в config.json или недоступна —
все вызовы тихо превращаются в no-op (fire-and-forget, свой try/except).

Что делает:
  • push_request(msg, text, kind, names) — отправляет заявку на дашборд;
  • start(client) — фоновый цикл, который раз в N секунд:
       1) опрашивает реакции на ОТКРЫТЫХ заявках (один батч-запрос get_reactions
          на чат) → если на заявке появилась галочка/реакция, говорит платформе
          «закрыто»;
       2) забирает с платформы команды «поставить ✓» (когда заявку закрыли мышкой
          на дашборде) и ставит реакцию в чате MAX.

Конфиг — блок "platform" в config.json:
  "platform": {
    "enabled": false,
    "url": "http://127.0.0.1:8090",
    "token": "arkona",
    "poll_seconds": 25,
    "close_on_any_reaction": true,
    "checkmark_reactions": ["✅","✔️","☑️","✔","✓","👍"],
    "chat_names": { "-73134611118804": "Незакрытые заявки Аркона" }
  }
"""
from __future__ import annotations
import os, re, json, asyncio, traceback

try:
    import aiohttp
except Exception:
    aiohttp = None

_BASE = os.path.dirname(os.path.abspath(__file__))
_PHONE_RE = re.compile(r"(?:\+7|8|7)[\s\-(]*\d{3}[\s\-)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}")

def _load_cfg() -> dict:
    try:
        with open(os.path.join(_BASE, "config.json"), "r", encoding="utf-8") as f:
            return (json.load(f) or {}).get("platform", {}) or {}
    except Exception:
        return {}

CFG = _load_cfg()
ENABLED = bool(CFG.get("enabled"))
URL     = (CFG.get("url") or "http://127.0.0.1:8090").rstrip("/")
TOKEN   = CFG.get("token", "arkona")
POLL    = int(CFG.get("poll_seconds", 25))
HIST_DEPTH = int(CFG.get("history_depth", 80))   # сколько последних сообщений тянуть для проверки реакций
# Авто-закрытие по реакции (опрос истории). В текущей сборке pymax разбор истории
# нестабилен (валидационные баги) → по умолчанию ВЫКЛ; закрываем кнопкой на дашборде
# (она ставит ✓ в чат MAX). Включить можно, когда появится надёжный способ чтения реакций.
POLL_REACTIONS = bool(CFG.get("poll_reactions", False))
CLOSE_ON_ANY = bool(CFG.get("close_on_any_reaction", True))
CHECKS  = set(CFG.get("checkmark_reactions", ["✅", "✔️", "☑️", "✔", "✓", "👍"]))
CHAT_NAMES = {str(k): v for k, v in (CFG.get("chat_names") or {}).items()}

_TIMEOUT = aiohttp.ClientTimeout(total=8) if aiohttp else None


def _patch_lenient_history():
    """pymax падает целиком, если ОДНО сообщение в истории не валидируется
    (анимоджи/стикер и пр.) → fetch_history бросает '1 validation error for
    Message' и реакции не читаются. Делаем разбор списка толерантным: битые
    элементы пропускаем, валидные оставляем. Патчим ссылку в messages.service
    (fetch_history использует именно её). Только при включённой платформе."""
    if not ENABLED:
        return
    try:
        import pymax.api.messages.service as _svc

        def _lenient(response, key, model):
            items = _svc.payload_item(response, key) or []
            out = []
            for it in items:
                try:
                    out.append(model.model_validate(it))
                except Exception:
                    continue
            return out

        _svc.parse_payload_list = _lenient
        print("[platform] патч толерантного разбора истории применён", flush=True)
    except Exception as e:
        print("[platform] не удалось пропатчить разбор истории:", e, flush=True)


_patch_lenient_history()


def _patch_int_ids():
    """pymax шлёт messageId/messageIds СТРОКАМИ → сервер MAX отвечает
    «Expected number» и валит get_reactions/add_reaction/remove_reaction.
    Конвертируем числовые id в int при сериализации payload."""
    if not ENABLED:
        return
    try:
        from pymax.api.messages import payloads as P

        def _intify(d):
            if isinstance(d.get("messageId"), str):
                try: d["messageId"] = int(d["messageId"])
                except Exception: pass
            if isinstance(d.get("messageIds"), list):
                out = []
                for x in d["messageIds"]:
                    try: out.append(int(x))
                    except Exception: out.append(x)
                d["messageIds"] = out
            return d

        for cls in (P.AddReactionPayload, P.GetReactionsPayload, P.RemoveReactionPayload):
            _orig = cls.to_payload
            def _mk(orig):
                def to_payload(self):
                    return _intify(orig(self))
                return to_payload
            cls.to_payload = _mk(_orig)
        print("[platform] патч числовых id реакций применён", flush=True)
    except Exception as e:
        print("[platform] не удалось пропатчить id реакций:", e, flush=True)


_patch_int_ids()


def _is_close_reaction(info) -> bool:
    """info — ReactionInfo (pydantic) от pymax. Решаем: считать ли заявку закрытой."""
    try:
        total = getattr(info, "total_count", 0) or 0
        if total <= 0:
            return False
        if CLOSE_ON_ANY:
            return True
        for c in (getattr(info, "counters", None) or []):
            if str(getattr(c, "reaction", "")) in CHECKS:
                return True
        if str(getattr(info, "your_reaction", "") or "") in CHECKS:
            return True
        return False
    except Exception:
        return False


def _is_connected(client) -> bool:
    """Жив ли TCP-канал к MAX. Если структура другая — считаем, что жив (не мешаем)."""
    try:
        return bool(client.connection.transport.connected)
    except Exception:
        return True


def _first_line(text: str) -> str:
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if ln:
            return ln[:120]
    return "Заявка из MAX"


def _msg_created_ms(msg) -> int:
    import time
    t = getattr(msg, "time", None)
    if not t:
        return int(time.time() * 1000)
    t = int(t)
    return t if t > 1_000_000_000_000 else t * 1000   # сек → мс


# ----------------------------- отправка заявки --------------------------------
async def _post(session, path: str, payload: dict):
    try:
        async with session.post(f"{URL}{path}?token={TOKEN}", json=payload, timeout=_TIMEOUT) as r:
            return await r.json()
    except Exception:
        return None


def push_request(msg, text: str, kind: str, names, manager: str = "") -> None:
    """Фиксируем заявку на дашборде. Вызывать из on_message. Никогда не бросает."""
    if not (ENABLED and aiohttp):
        return
    try:
        text = text or ""
        phone_m = _PHONE_RE.search(text)
        req = {
            "id": str(msg.id),
            "chat_id": msg.chat_id,
            "object": _first_line(text),
            "tech": ", ".join([n for n in (names or []) if n and "без типа" not in n]) or "—",
            "manager": manager or "",
            "customer": "",
            "qty": "",
            "rate": "",
            "start": "",
            "duration": "",
            "contact": (phone_m.group(0).strip() if phone_m else ""),
            "text": text.strip(),
            "kind": kind,
            "source": CHAT_NAMES.get(str(msg.chat_id), "Чат MAX") + " · MAX",
            "createdAt": _msg_created_ms(msg),
        }
        asyncio.create_task(_push_request_task(req))
    except Exception:
        traceback.print_exc()


async def _push_request_task(req: dict):
    try:
        async with aiohttp.ClientSession() as s:
            await _post(s, "/ingest/request", req)
    except Exception:
        pass


# ----------------------------- фоновый цикл -----------------------------------
async def _loop(client):
    print(f"[platform] мост запущен → {URL} (опрос реакций каждые {POLL}с)", flush=True)
    while True:
        try:
            # Если канал к MAX лежит — не трогаем его и НЕ вычитываем команды
            # (чтобы react-back не потерялись), ждём восстановления связи.
            if not _is_connected(client):
                await asyncio.sleep(POLL)
                continue
            async with aiohttp.ClientSession() as s:
                # 1) забрать с платформы: открытые заявки + команды react-back
                data = None
                try:
                    async with s.get(f"{URL}/ingest/commands?token={TOKEN}", timeout=_TIMEOUT) as r:
                        data = await r.json()
                except Exception:
                    data = None

                if data:
                    # 1a) поставить ✓ в чате, если закрыли на дашборде
                    for cmd in (data.get("commands") or []):
                        if cmd.get("action") == "react":
                            try:
                                await client.add_reaction(int(cmd["chat_id"]),
                                                          str(cmd["message_id"]),
                                                          cmd.get("reaction", "✅"))
                            except Exception as e:
                                print("[platform] add_reaction err:", e, flush=True)

                    # 1b) реакции на открытых заявках — батч get_reactions (числовой
                    #     патч _patch_int_ids чинит «Expected number»). Опрашиваем только
                    #     заявки с реальным числовым id (синтетические rz-* пропускаем).
                    if POLL_REACTIONS:
                        open_map = data.get("open") or {}
                        for chat_id, ids in open_map.items():
                            num_ids = [str(i) for i in ids if str(i).isdigit()]
                            if not num_ids:
                                continue
                            try:
                                reactions = await client.get_reactions(int(chat_id), num_ids)
                            except Exception as e:
                                print("[platform] get_reactions err:", e, flush=True)
                                continue
                            for mid, info in (reactions or {}).items():
                                if _is_close_reaction(info):
                                    await _post(s, "/ingest/close", {"id": str(mid), "by": "reaction"})
        except Exception:
            traceback.print_exc()
        await asyncio.sleep(POLL)


# ----------------------- реакции через RAW-кадры (push) -----------------------
# MAX шлёт уведомления о реакциях опкодами 155 (NOTIF_MSG_REACTIONS_CHANGED) и
# 156 (NOTIF_MSG_YOU_REACTED). Они приходят как RAW (уже разобранный dict) —
# в обход багов разбора моделей get_reactions/fetch_history.
REACTION_OPCODES = {155, 156}

def _find_first(payload, keys):
    """Рекурсивно ищем первое значение по любому из имён ключей."""
    if isinstance(payload, dict):
        for k, v in payload.items():
            if str(k) in keys and isinstance(v, (int, str)):
                return v
        for v in payload.values():
            r = _find_first(v, keys)
            if r is not None:
                return r
    elif isinstance(payload, list):
        for v in payload:
            r = _find_first(v, keys)
            if r is not None:
                return r
    return None

def _extract_reaction_target(payload):
    """Достаём (chat_id, message_id, reactor_id) из payload кадра реакции."""
    mid = _find_first(payload, {"messageId", "msgId", "message_id", "msgID"})
    if mid is None:
        msg = payload.get("message") if isinstance(payload, dict) else None
        if isinstance(msg, dict):
            mid = msg.get("id")
    cid = _find_first(payload, {"chatId", "chat_id", "chatID"})
    # кто поставил реакцию (для атрибуции в отчёте)
    rid = _find_first(payload, {"reactor", "reactorId", "userId", "user_id", "sender", "senderId", "fromUserId"})
    return (cid, mid, rid) if mid is not None else None

def register_raw(client) -> None:
    """Повесить обработчик RAW-кадров для реакций. Закрывает заявку при реакции."""
    if not (ENABLED and aiohttp):
        return
    try:
        @client.on_raw()
        async def _on_raw(frame, _c=None):
            try:
                op = getattr(frame, "opcode", None)
                if op not in REACTION_OPCODES:
                    return
                payload = getattr(frame, "payload", None) or {}
                # лог структуры (помогает донастроить извлечение под реальный формат MAX)
                try:
                    snippet = json.dumps(payload, ensure_ascii=False, default=str)[:500]
                except Exception:
                    snippet = str(payload)[:500]
                print(f"[platform] RAW реакция opcode={op} payload={snippet}", flush=True)
                tgt = _extract_reaction_target(payload)
                if tgt and tgt[1] is not None:
                    chat_id, mid, rid = tgt
                    # имя реактора — из общего кэша форвардера _NAME_CACHE
                    by_name = ""
                    if rid is not None:
                        try:
                            import max_listener as _ml
                            by_name = await _ml._resolve_name(rid)
                        except Exception:
                            pass
                    async with aiohttp.ClientSession() as s:
                        r = await _post(s, "/ingest/close",
                                        {"id": str(mid), "by": "reaction", "by_name": by_name})
                    print(f"[platform] реакция → закрываю заявку msg_id={mid} reactor={rid} name={by_name!r} (ответ={r})", flush=True)
            except Exception:
                traceback.print_exc()
        print("[platform] обработчик реакций (on_raw) зарегистрирован", flush=True)
    except Exception as e:
        print("[platform] не удалось повесить on_raw:", e, flush=True)


def start(client) -> None:
    """Запустить мост: фоновый цикл + обработчик реакций. Вызывать из on_start."""
    if not (ENABLED and aiohttp):
        if not ENABLED:
            print("[platform] мост выключен (platform.enabled=false)", flush=True)
        return
    try:
        register_raw(client)
        asyncio.create_task(_loop(client))
    except Exception:
        traceback.print_exc()
