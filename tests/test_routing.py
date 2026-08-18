# -*- coding: utf-8 -*-
"""Тест ядра маршрутизации (чистая логика, без БД/сети).
Запуск: .venv/Scripts/python.exe tests/test_routing.py"""
import random, sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from app.engine.routing import (
    CatRef, GroupRef, classify, classify_all, strip_tags, detect_categories, route,
    select_groups,
)

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")

cats = [
    CatRef(1, "Манипулятор", ["манипулятор", "кму", "воровайка"]),
    CatRef(2, "Самосвал", ["самосвал", "сыпуч"]),
]

# --- разбор ---
check("classify заявка", classify("Нужен кран #заявка") == (True, False))
check("classify свободная", classify("сдам #свободнаятехника") == (False, True))
check("classify без тегов", classify("просто текст") == (False, False))
check("strip_tags убирает тег", "#" not in strip_tags("Кран #заявка завтра"))

check("detect Манипулятор", [c.id for c in detect_categories("нужна воровайка", cats)] == [1])
check("detect два типа", set(c.id for c in detect_categories("манипулятор и самосвал", cats)) == {1, 2})
check("detect ничего", detect_categories("экскаватор нужен", cats) == [])

# --- граница слова (аудит-фикс): ключевое слово не должно ловиться ВНУТРИ другого ---
cats_wb = [CatRef(10, "Автокран", ["кран"]), CatRef(11, "Трал", ["трал"])]
check("кран НЕ ловится в 'на экране'", detect_categories("заявка на экране монитора", cats_wb) == [])
check("трал НЕ ловится в 'центральная'", detect_categories("ул. Центральная 5", cats_wb) == [])
check("кран ЛОВИТСЯ как слово", [c.id for c in detect_categories("нужен кран 25т", cats_wb)] == [10])

# --- тег #заяв\\w* (аудит-фикс): ловит формы без 'к' ---
from app.engine.routing import HASHTAG_RE
check("тег #заявка ловится", bool(HASHTAG_RE.search("кран #заявка")))
check("тег #заяв ловится", bool(HASHTAG_RE.search("кран #заяв")))
check("тег #заявочка ловится", bool(HASHTAG_RE.search("кран #заявочка")))

r = route("Манипулятор 10т, тел 8 900 123 45 67 #заявка", cats)
check("route kind Заявка", r and r.kind == "Заявка")
check("route matched Манипулятор", r and [c.id for c in r.matched] == [1])
check("route contact телефон", r and r.contact.replace(" ", "") in ("89001234567", "8900123 4567".replace(" ", "")))
check("route без тега → None", route("просто текст", cats) is None)

rf = route("Свободен манипулятор #свободнаятехника", cats)
check("route свободная техника", rf and rf.kind == "Свободная техника")

# --- #общий (просьба 04.08): модификатор «разослать по всем аккаунтам команды»,
#     комбинируется с ЛЮБЫМ из основных тегов, а не только с #заявка ---
check("classify_all: #общий распознан", classify_all("#общий #заявка кран")["common"] is True)
check("classify_all: без #общий → False", classify_all("#заявка кран")["common"] is False)
check("classify_all: #общая (окончание) тоже ловится",
      classify_all("#общая #заявка кран")["common"] is True)
check("strip_tags убирает #общий из текста", "общий" not in strip_tags("#общий #заявка кран").lower())

r_common = route("#общий #заявка кран 25т", cats)
check("route: #общий + #заявка → kind Заявка, common=True",
      r_common and r_common.kind == "Заявка" and r_common.common is True)
r_common_free = route("#общий #свободнаятехника манипулятор простаивает", cats)
check("route: #общий комбинируется со #свободнаятехника",
      r_common_free and r_common_free.kind == "Свободная техника" and r_common_free.common is True)
r_common_mash = route("#общий #машинист требуется экскаваторщик", cats)
check("route: #общий комбинируется с #машинист",
      r_common_mash and r_common_mash.kind == "Машинист" and r_common_mash.common is True)
r_no_common = route("#заявка кран 25т", cats)
check("route: без #общий → common=False", r_no_common and r_no_common.common is False)

# --- разбор 17.08 (жалоба Анара): «свободная техника попадает в профильные
#     чаты, а не по свободной» — менеджер копирует шаблон заявки (там уже
#     стоит #заявка) и просто дописывает #свободно рядом, не убирая первый
#     тег. Раньше при ОБОИХ тегах разом kind скатывался в generic «Заявка»
#     (условие было `tags["free"] and not tags["zayavka"]`) — is_free в
#     manager.py оказывался False, и сообщение улетало в категорийные чаты
#     вместо предназначенных «свободная техника». #чс того же бага не ловил
#     именно потому, что для него условия «and not zayavka» никогда не было. ---
r_both_free = route("#заявка #свободно манипулятор простаивает", cats)
check("оба тега разом (#заявка + #свободно) → побеждает Свободная техника, "
      "не откатывается в generic «Заявка»",
      r_both_free and r_both_free.kind == "Свободная техника")

r_both_mash = route("#заявка #машинист требуется экскаваторщик", cats)
check("оба тега разом (#заявка + #машинист) → побеждает Машинист",
      r_both_mash and r_both_mash.kind == "Машинист")

r_both_chs = route("#заявка #чс не платит за аренду", cats)
check("оба тега разом (#заявка + #чс) → побеждает ЧС (контроль: этот "
      "случай и раньше работал верно, приоритет не должен был сломаться)",
      r_both_chs and r_both_chs.kind == "ЧС")

# Порядок тегов в тексте не должен влиять на результат — тег может стоять
# и до, и после текста заявки.
r_free_first = route("#свободно #заявка манипулятор простаивает", cats)
check("тот же результат независимо от порядка тегов в тексте",
      r_free_first and r_free_first.kind == "Свободная техника")

# --- выбор групп ---
groups = []
# 5 профильных манипулятора, 3 самосвала, 10 общих, 2 свободных — на платформе telegram
for i in range(5): groups.append(GroupRef(i+1, "telegram", f"mani{i}", category_id=1))
for i in range(3): groups.append(GroupRef(i+10, "telegram", f"sam{i}", category_id=2))
for i in range(10): groups.append(GroupRef(i+20, "telegram", f"common{i}", category_id=None))
for i in range(2): groups.append(GroupRef(i+40, "telegram", f"free{i}", is_free_tech=True))
# группы на другой платформе — не должны попадать
for i in range(4): groups.append(GroupRef(i+50, "whatsapp", f"wa{i}", category_id=1))

rng = random.Random(42)
sel = select_groups(groups, "telegram", {1}, target=8, rng=rng)
sel_ids = {g.group_id for g in sel}
check("выбор: только telegram", all(g.platform == "telegram" for g in sel))
check("выбор: все 5 профильных манипулятора вошли", {f"mani{i}" for i in range(5)} <= sel_ids)
check("выбор: добор общими до target=8", len(sel) == 8)
check("выбор: свободные-чаты не в обычной рассылке", not any(g.is_free_tech for g in sel))
check("выбор: самосвал (чужая категория) не вошёл", not any(gid.startswith("sam") for gid in sel_ids))

# дедуп между аккаунтами: исключаем уже занятые
sel2 = select_groups(groups, "telegram", {1}, target=8, exclude_group_ids=sel_ids, rng=rng)
check("дедуп: второй проход не пересекается с первым", not (sel_ids & {g.group_id for g in sel2}))

# свободная техника → только free-чаты
self_free = select_groups(groups, "telegram", set(), target=8, is_free=True, rng=rng)
check("свободная: только is_free_tech", {g.group_id for g in self_free} == {"free0", "free1"})

# нет категорий вовсе → шлём из общих
sel3 = select_groups(groups, "telegram", set(), target=4, rng=rng)
check("без категорий → общие, до target", len(sel3) == 4 and all(g.category_id is None for g in sel3))

print(f"\nИТОГ: OK={ok} FAIL={fail}")
sys.exit(1 if fail else 0)
