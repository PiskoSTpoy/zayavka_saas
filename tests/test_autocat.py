# -*- coding: utf-8 -*-
"""Тест МАКСИМАЛЬНОГО авто-разбора групп по категориям (богатый словарь).
Проверяет, что реальные названия спецтех-чатов сразу падают в нужную категорию,
без ручной привязки. Запуск: .venv/Scripts/python.exe tests/test_autocat.py"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from app.engine.default_categories import DEFAULT_CATEGORIES
from app.engine.group_filter import classify_name

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class Cat:
    def __init__(self, i, n, kws): self.id=i; self.name=n; self.keywords=kws

# как seed_default_categories: категории в порядке DEFAULT_CATEGORIES
cats = [Cat(i+1, n, kws) for i, (n, kws) in enumerate(DEFAULT_CATEGORIES)]
byname = {c.name: c.id for c in cats}

def cat_of(title):
    v = classify_name(title, cats)
    if isinstance(v, int):
        return next(c.name for c in cats if c.id == v)
    return v  # 'common' | 'drop'

# --- реальные названия спецтех-групп → ожидаемая категория ---
CASES = [
    ("Самосвалы Москва 20-30 куб",       "Самосвал"),
    ("Приму грунт / щебень песок",        "Самосвал"),
    ("КМУ манипуляторы МО",               "Манипулятор (КМУ)"),
    ("Воровайки и манипуляторы",          "Манипулятор (КМУ)"),
    ("Экскаваторы-погрузчики JCB",        "Экскаватор-погрузчик"),
    ("Экскаваторы гусеничные МО",         "Экскаватор"),
    ("Автокраны 25-50т вездеход",         "Автокран"),
    ("Автовышки АГП аренда",              "Автовышка (АГП)"),
    ("Фронтальные погрузчики / уборка снега", "Фронтальный погрузчик"),
    ("Вилочные погрузчики склад",         "Вилочный погрузчик"),
    ("Тралы негабарит перевозки техники", "Трал / негабарит"),
    ("Длинномеры шаланды 13м",            "Длинномер / шаланда"),
    ("Бульдозеры отвал планировка",       "Бульдозер"),
    ("Грейдеры дорожные",                 "Грейдер"),
    ("Катки виброкаток уплотнение",       "Каток"),
    ("Ямобур бурение свай",               "Ямобур"),
    ("Миксеры доставка бетона",           "Миксер / бетон"),
    ("Автобетононасос подача бетона",     "Автобетононасос"),
    ("Эвакуаторы 24ч",                    "Эвакуатор"),
    ("Илосос ассенизатор откачка",        "Илосос / ассенизатор"),
]
for title, expect in CASES:
    got = cat_of(title)
    check(f"{title!r} → {expect}", got == expect)

# --- общий спец без конкретики → common ---
for title in ["Аренда спецтехники ЦФО", "Заявки на технику 24/7", "Услуги спецтехники"]:
    check(f"{title!r} → common", cat_of(title) == "common")

# --- личное → drop ---
for title in ["Велосипедный движ", "Др рождения", "Соседи по дому", "Английский клуб"]:
    check(f"{title!r} → drop", cat_of(title) == "drop")

# --- покрытие: сколько кейсов реально разложилось по категориям ---
categorized = sum(1 for t, e in CASES if isinstance(classify_name(t, cats), int))
check(f"по категориям разложено {categorized}/{len(CASES)} (макс. авто-разбор)",
      categorized == len(CASES))

print(f"\nИТОГ: OK={ok} FAIL={fail}")
sys.exit(1 if fail else 0)
