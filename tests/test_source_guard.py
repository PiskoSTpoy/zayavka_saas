# -*- coding: utf-8 -*-
"""КРИТИЧНО: фильтр чата-источника должен быть FAIL-CLOSED.
Баг, который ловим: при пустом списке источников слушатели считали заявкой ЛЮБОЕ
сообщение из ЛЮБОГО чата аккаунта → рассылка чужих сообщений по сотням групп.
Запуск: .venv/Scripts/python.exe tests/test_source_guard.py"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from app.engine.routing import accept_from_source

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


# --- ГЛАВНОЕ: пустой список источников = НЕ принимать ничего ---
check("пустой set источников → отказ", accept_from_source(-100123, set()) is False)
check("пустой list источников → отказ", accept_from_source(-100123, []) is False)
check("None источников → отказ", accept_from_source(-100123, None) is False)

# --- обычная работа ---
src = {-1001112223334}
check("сообщение ИЗ источника → принять", accept_from_source(-1001112223334, src) is True)
check("сообщение из чужого чата → отказ", accept_from_source(-1009998887776, src) is False)
check("личка (положительный id) → отказ", accept_from_source(42, src) is False)

# --- MAX: сравнение по abs (минус мог потеряться при ручном вводе) ---
mx = {-77322422394938}
check("MAX: точное совпадение → принять", accept_from_source(-77322422394938, mx, match_abs=True) is True)
check("MAX: id без минуса → принять (abs)", accept_from_source(77322422394938, mx, match_abs=True) is True)
check("MAX: чужой чат → отказ", accept_from_source(-69326135582874, mx, match_abs=True) is False)
check("MAX: пустые источники → отказ даже с abs", accept_from_source(-77322422394938, set(), match_abs=True) is False)

# --- мусорный ввод не должен «открывать» фильтр ---
check("chat_id None → отказ", accept_from_source(None, src) is False)
check("chat_id мусор → отказ", accept_from_source("abc", src) is False)
check("источники мусор → отказ", accept_from_source(-100123, {"abc"}) is False)
check("строковый id источника совпадает → принять", accept_from_source(-100123, {"-100123"}) is True)

# --- несколько источников ---
multi = {-111, -222}
check("несколько источников: первый", accept_from_source(-111, multi) is True)
check("несколько источников: второй", accept_from_source(-222, multi) is True)
check("несколько источников: посторонний", accept_from_source(-333, multi) is False)

print(f"\nИТОГ: OK={ok} FAIL={fail}")
sys.exit(1 if fail else 0)
