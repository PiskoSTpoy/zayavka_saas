# -*- coding: utf-8 -*-
"""Робастный декод MAX-фрейма: список-ключ (unhashable) и поток из нескольких
msgpack-объектов не должны ронять разбор LOGIN-ответа (иначе пустой ответ →
повтор входа → «Must be NEW session»). Запуск:
.venv/Scripts/python.exe tests/test_max_decode.py"""
import os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SAAS_SECRET_KEY", "x" * 43 + "=")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")

import msgpack
from app.engine.max_adapter import _robust_unpack_first_dict

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


# ── 1) обычный LOGIN-ответ с профилем ──
raw1 = msgpack.packb({"profile": {"id": 5}, "token": "P", "chats": []}, use_bin_type=True)
d1 = _robust_unpack_first_dict(raw1)
check("обычный dict разобран, профиль на месте",
      isinstance(d1, dict) and d1.get("profile", {}).get("id") == 5)

# ── 2) map со СПИСКОМ-КЛЮЧОМ (unhashable для обычного unpackb) ──
# msgpack: fixmap(1)=0x81, array[1,2]=0x92 01 02, 'x'=0xa1 78  → {[1,2]:'x'}
raw2 = bytes([0x81, 0x92, 0x01, 0x02, 0xa1, 0x78])
# обычный unpackb на этом падает:
raised = False
try:
    msgpack.unpackb(raw2, strict_map_key=False)
except TypeError:
    raised = True
check("голый unpackb на списке-ключе падает (воспроизводим баг)", raised)
d2 = _robust_unpack_first_dict(raw2)
check("робастный декод НЕ падает на списке-ключе",
      isinstance(d2, dict) and d2.get("[1, 2]") == "x")

# ── 3) ПОТОК: полезный payload + хвост (как ExtraData у MAX) → берём ПЕРВЫЙ dict ──
raw3 = msgpack.packb({"profile": {"id": 7}, "token": "Z"}, use_bin_type=True) \
       + msgpack.packb({"trailing": True}, use_bin_type=True)
raised3 = False
try:
    msgpack.unpackb(raw3, strict_map_key=False)   # ExtraData
except Exception:
    raised3 = True
check("голый unpackb на потоке падает (ExtraData)", raised3)
d3 = _robust_unpack_first_dict(raw3)
check("поток: взят ПЕРВЫЙ dict (payload), профиль доступен",
      isinstance(d3, dict) and d3.get("profile", {}).get("id") == 7)

# ── 4) список-ключ + хвост одновременно ──
raw4 = raw2 + msgpack.packb({"a": 1}, use_bin_type=True)
d4 = _robust_unpack_first_dict(raw4)
check("список-ключ + хвост: разобран первый dict", isinstance(d4, dict))

# ── 5) полный мусор → None (честно сигналим непарсимость) ──
check("мусор → None", _robust_unpack_first_dict(b"\xc1\xc1\xc1\xc1") is None)
check("пусто → None", _robust_unpack_first_dict(b"") is None)

print(f"\nИТОГ: OK={ok} FAIL={fail}")
sys.exit(1 if fail else 0)
