# -*- coding: utf-8 -*-
"""Вытаскивает СЕГОДНЯШНИЕ сообщения из чата-источника MAX, помечает реальные
заявки и какие из них уже разосланы (по dedup.json + вручную отправленный длиномер).

  python today_zayavki.py            -> СУХОЙ ПРОГОН (только показать)
  python today_zayavki.py all        -> отправить все НЕотправленные
  python today_zayavki.py 2,3        -> отправить заявки #2 и #3 из списка

Запускать при ОСТАНОВЛЕННОМ max_listener (свободная MAX-сессия)."""
import asyncio
import datetime
import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.request

import msgpack
from pymax import Client
from pymax.api.auth import service as _svc
from pymax.protocol.tcp import payload as _mp


# --- монкипатчи как в max_listener (логин + устойчивый decode) ---
async def _patched_mobile_login(self):
    s = self.app.session
    if s is None:
        raise RuntimeError("no session")
    sync = self.app.config.sync.resolve(s.sync)
    frame = _svc.SyncPayload.from_sync_state(user_agent=self.app.config.device.user_agent, token=s.token, sync=sync)
    resp = await self.app.invoke(_svc.Opcode.LOGIN, frame.to_payload())
    if isinstance(getattr(resp, "payload", None), dict):
        p = resp.payload
        if not p.get("token"):
            p["token"] = s.token
        for ch in (p.get("chats") or []):
            if isinstance(ch, dict):
                ch.pop("lastMessage", None)
                ch.pop("pinnedMessage", None)
    lr = _svc.require_payload_model(resp, _svc.LoginResponse)
    await self._update_session(lr)
    return lr


_svc.AuthService.mobile_login = _patched_mobile_login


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


_orig_decode = _mp.MsgpackPayloadCodec.decode


def _safe_decode(self, b):
    if not b:
        return {}
    try:
        return _orig_decode(self, b)
    except Exception:
        for r in (False, True):
            try:
                o = msgpack.unpackb(b, raw=r, strict_map_key=False, object_pairs_hook=_hashable_pairs)
                if isinstance(o, dict):
                    return o
            except Exception:
                continue
        return {}


_mp.MsgpackPayloadCodec.decode = _safe_decode

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG = json.load(open(os.path.join(BASE, "config.json"), encoding="utf-8"))
ROUTES = CONFIG["routes"]
SRC = int(CONFIG["max"]["source_chat_ids"][0])

PHONE_RE = re.compile(r'(?:\+7|8|7)\s*\(?\d{3}\)?[\s\-]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}')
DATE_RE = re.compile(r'\b\d{1,2}[.\-/]\d{1,2}(?:[.\-/]\d{2,4})?\b')
PAY_RE = re.compile(r'(нал|безнал|\bбн\b|ндс|оплат)', re.I)


def has_phone(t):
    return bool(PHONE_RE.search(t.replace('\n', ' ')))


def looks_like(t):
    if has_phone(t):
        return True
    return bool(DATE_RE.search(t)) and bool(PAY_RE.search(t))


def detect(t):
    low = t.lower()
    return [r["name"] for r in ROUTES if any(k.lower() in low for k in r.get("keywords", []))]


def texthash(t):
    return hashlib.md5(re.sub(r"\s+", " ", t.strip().lower()).encode("utf-8")).hexdigest()


DEDUP_PATH = os.path.join(BASE, "dedup.json")
dedup = json.load(open(DEDUP_PATH, encoding="utf-8")) if os.path.exists(DEDUP_PATH) else {"ids": {}, "texts": {}}
SENT_HASHES = set(dedup.get("texts", {}).keys())
# длиномер уже разослан вручную в этой сессии:
SENT_HASHES.add(texthash("Требуется\n19.06\nДлиномер\nЗеленоград-Балашиха\nВезём бытовки\nБН с НДС\n89099987903 Данила"))

SEND = sys.argv[1] if len(sys.argv) > 1 else ""

client = Client(phone=CONFIG["max"]["phone"], session_name="max_session.db", work_dir=os.path.join(BASE, "max_cache"))


def post(url, groups, text):
    if not groups:
        return {"skip": 0}
    data = json.dumps({"text": text, "group_ids": groups}).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return {"error": str(e)}


@client.on_start()
async def on_start(_c=None):
    hist = await client.fetch_history(SRC, backward=300)
    today = datetime.date.today()
    _times = [datetime.datetime.fromtimestamp((m.time or 0) / 1000) for m in (hist or []) if m.time]
    if _times:
        print(f"[охват] получено {len(hist)} сообщений, с {min(_times):%d.%m %H:%M} по {max(_times):%d.%m %H:%M}", flush=True)
    cands = []
    for m in (hist or []):
        t = (m.text or "").strip()
        if not t:
            continue
        try:
            dt = datetime.datetime.fromtimestamp((m.time or 0) / 1000)
        except Exception:
            dt = None
        if dt and dt.date() != today:
            continue
        if not looks_like(t):
            continue  # не заявка (нет телефона/даты+оплаты) — пропускаем
        types = detect(t)  # может быть пусто => нераспознанный тип => в общие
        h = texthash(t)
        cands.append({"id": m.id, "time": dt, "types": types, "text": t, "hash": h, "sent": h in SENT_HASHES})

    print(f"\n=== СЕГОДНЯШНИЕ ЗАЯВКИ В ИСТОЧНИКЕ ({today}) — найдено {len(cands)} ===", flush=True)
    for i, c in enumerate(cands, 1):
        flag = "[УЖЕ ОТПРАВЛЕНО]" if c["sent"] else "[НЕ ОТПРАВЛЕНО]"
        tm = c["time"].strftime("%H:%M") if c["time"] else "?"
        print(f"\n#{i} {flag} тип={c['types']} время={tm}", flush=True)
        print("   " + c["text"].replace("\n", "\n   "), flush=True)

    if not SEND:
        print("\n(СУХОЙ ПРОГОН — ничего не отправлено)", flush=True)
        os._exit(0)

    if SEND == "all":
        sel = [c for c in cands if not c["sent"]]
    else:
        want = {int(x) for x in SEND.split(",") if x.strip().isdigit()}
        sel = [c for i, c in enumerate(cands, 1) if i in want]

    print(f"\n=== ОТПРАВЛЯЮ {len(sel)} заявок ===", flush=True)
    for c in sel:
        # Распознан тип -> профильные + добор общими; нераспознан -> только общие.
        if c["types"]:
            route = [r for r in ROUTES if r["name"] == c["types"][0]][0]
            WA1 = list(route.get("group_ids", []))
            TGprofile = list(route.get("tg_group_ids", []))
            MXprofile = [int(x) for x in route.get("max_group_ids", [])]
        else:
            WA1 = []
            TGprofile = []
            MXprofile = []
        common = [g for g in CONFIG.get("common_group_ids", []) if g not in set(WA1)]
        target = random.randint(12, 16)
        need = max(0, target - len(WA1))
        WA1all = WA1 + random.sample(common, min(need, len(common)))
        TG = TGprofile + [g for g in CONFIG.get("tg_common_group_ids", []) if g not in TGprofile]
        MX = MXprofile + [int(x) for x in CONFIG.get("max_common_group_ids", []) if int(x) not in MXprofile]
        r1 = post("http://127.0.0.1:8765/broadcast", WA1all, c["text"])
        rt = post("http://127.0.0.1:8770/broadcast", TG, c["text"])
        ok = 0
        for j, gid in enumerate(MX):
            try:
                await client.send_message(gid, c["text"])
                ok += 1
            except Exception as e:
                print(f"  MAX fail {gid}: {e}", flush=True)
            if j < len(MX) - 1:
                await asyncio.sleep(random.uniform(5, 8))
        print(f"  {c['types']}: WA1={r1} ({len(WA1all)}гр) | TG={rt} | MAX={ok}/{len(MX)}", flush=True)
        dedup.setdefault("texts", {})[c["hash"]] = time.time()
        dedup.setdefault("ids", {})[str(c["id"])] = time.time()

    json.dump(dedup, open(DEDUP_PATH, "w", encoding="utf-8"))
    print("\n=== ГОТОВО ===", flush=True)
    os._exit(0)


async def main():
    await client.start()


if __name__ == "__main__":
    asyncio.run(main())
