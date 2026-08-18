# -*- coding: utf-8 -*-
"""ЧАТ ПОЛУЧАЕТ ЗАЯВКИ ПО ВСЕМ ТИПАМ, КОТОРЫЕ САМ НАЗВАЛ.

Требование владельца 11.08: «если видим профильное слово — относим к профильным
чатам, а не к общим». Прямо это делать было нельзя, пока чат хранил ОДНУ
категорию: название часто перечисляет несколько типов, и на живой базе 11.08
таких чатов оказалось 115 из 827.

  «Аренда Кранов, Автовышек, Манипуляторов» → хранил только «Манипулятор».
  Заявки на автокран и автовышку туда не шли ВООБЩЕ — молча, без ошибок в логе.

Дыру частично затыкал флаг «универсальный» (шлём туда всё подряд), но он же и
устроил инцидент 10.08: в чат тралов посыпались катки с миксерами, админ выгнал
наш номер. Теперь честно: все названные типы — профиль, ничего сверх.

Запуск: .venv/Scripts/python.exe tests/test_multi_category.py"""
import random
import sys
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.engine import group_filter, routing
from app.engine.group_filter import _Cat

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


# Ключевые слова взяты ИЗ ЖИВОЙ БАЗЫ (тенант 3), а не придуманы: в первой версии
# теста я задал их на глаз, и «Автовышек» не совпало с «автовышк» из-за беглой «е».
# У реальной категории для этого есть отдельный корень «автовыш» — тест обязан
# проверять то, что работает у клиента, а не удобный вымысел.
CATS = [
    _Cat(1, "Манипулятор (КМУ)", ["манипулятор", "манипул", "кму", "воровайк",
                                  "кран-манипул", "кран манипул", "маник"]),
    _Cat(2, "Автокран", ["автокран", "автокр", "кран 25", "кран 32", "кран"]),
    _Cat(3, "Автовышка (АГП)", ["автовышк", "автовыш", "вышк", "агп", "люльк"]),
    _Cat(4, "Трал / негабарит", ["трал", "низкорам", "негабарит", "автотрал"]),
    _Cat(5, "Длинномер / шаланда", ["длинномер", "длином", "шаланд"]),
    _Cat(6, "Эвакуатор", ["эвакуатор"]),
    _Cat(7, "Каток", ["каток"]),
    _Cat(8, "Экскаватор", ["экскаватор", "экскав"]),
]
RC = [routing.CatRef(c.id, c.name, c.keywords) for c in CATS]


def names(ids):
    m = {c.id: c.name for c in CATS}
    return [m[i] for i in ids]


# ------------------------------------------------- 1. разбор названия
print("── 1. Из названия достаём ВСЕ типы техники, а не первый ──")

CASES = [
    ("Аренда Кранов, Автовышек, Манипуляторов", {1, 2, 3}),
    ("АВТОКРАНЫ,АВТОВЫШКИ КМУ", {1, 2, 3}),
    ("ЭВАКУАТОРЫ-Тралы Москва", {4, 6}),
    ("ТРАЛЫ ШАЛАНДЫ / RUKKI PRO", {4, 5}),
    ("Кран Манипулятор Длинномер", {1, 2, 5}),
    ("🔥Экскаватор погрузчик ЭП🔥", {8}),
    ("Спецтехника Москва", set()),
]
for title, want in CASES:
    got = set(group_filter.name_categories(title, CATS))
    check(f"{title[:44]:44} → {sorted(names(want)) if want else '—'}", got == want)

print("\n── 2. Первым идёт тип, названный в заголовке раньше ──")
check("«ЭВАКУАТОРЫ-Тралы» → главный «Эвакуатор»",
      group_filter.name_categories("ЭВАКУАТОРЫ-Тралы Москва", CATS)[0] == 6)
check("«ТРАЛЫ ШАЛАНДЫ» → главный «Трал»",
      group_filter.name_categories("ТРАЛЫ ШАЛАНДЫ / RUKKI PRO", CATS)[0] == 4)

# ------------------------------------------- 3. профиль вместо общего
print("\n── 3. Есть профильное слово → чат профильный, а не общий ──")
check("«ТРАЛЫ … ПЕРЕВОЗКА СПЕЦТЕХНИКИ» не универсальный",
      group_filter.is_universal_name(
          "тралы площадки борты rf (перевозка спецтехники и оборудования)",
          has_profile=True) is False)
check("«УСЛУГИ АРЕНДА СПЕЦТЕХНИКИ САМОСВАЛ ЭКСКАВАТОР» тоже профильный",
      group_filter.is_universal_name(
          "услуги аренда спецтехники самосвал экскаватор /24.",
          has_profile=True) is False)
check("«Спецтехника Москва» БЕЗ профиля остаётся универсальным",
      group_filter.is_universal_name("спецтехника москва", has_profile=False) is True)

# ---------------------------------------------- 4. сквозь маршрутизацию
print("\n── 4. Сквозь маршрутизацию: чат берёт заявки по всем своим типам ──")

KMU = "kmu@g.us"


def pool(extra):
    """Чат «Аренда Кранов, Автовышек, Манипуляторов» + пара общих для добора."""
    g = [routing.GroupRef(id=1, platform="whatsapp", group_id=KMU,
                          title="Аренда Кранов, Автовышек, Манипуляторов",
                          category_id=1, extra_cats=extra, account_id=7)]
    for i in (2, 3):
        g.append(routing.GroupRef(id=i, platform="whatsapp", group_id=f"o{i}@g.us",
                                  title="Спецтехника Москва", category_id=None,
                                  account_id=7, is_universal=True))
    return g


def goes(text, groups):
    res = routing.route(text, RC)
    assert res, text
    sel = routing.select_groups(groups, "whatsapp", {m.id for m in res.matched},
                                target=10, rng=random.Random(0), cursors={},
                                pool_key="t")
    return any(x.group_id == KMU for x in sel)


check("БЫЛО (одна категория): заявка на автокран мимо чата кранов",
      goes("#заявка нужен автокран 25 тонн в Химки", pool(())) is False)
check("СТАЛО: заявка на автокран доходит",
      goes("#заявка нужен автокран 25 тонн в Химки", pool((2, 3))) is True)
check("СТАЛО: заявка на автовышку доходит",
      goes("#заявка нужна автовышка на 18 метров", pool((2, 3))) is True)
check("главный тип работал и раньше — манипулятор доходит",
      goes("#заявка нужен манипулятор 10 тонн", pool((2, 3))) is True)
check("чужая заявка (каток) в этот чат НЕ идёт",
      goes("#заявка нужен каток на объект", pool((2, 3))) is False)

print("\n── 5. Профильный чат не участвует в доборе чужих заявок ──")
# Ровно то, из-за чего выгнали из группы тралов: чат с профилем добирал всё.
tral = [routing.GroupRef(id=1, platform="whatsapp", group_id="tral@g.us",
                         title="ТРАЛЫ ШАЛАНДЫ", category_id=4, extra_cats=(5,),
                         account_id=7)]
tral += [routing.GroupRef(id=i, platform="whatsapp", group_id=f"o{i}@g.us",
                          title="Спецтехника Москва", category_id=None,
                          account_id=7, is_universal=True) for i in (2, 3)]


def tral_gets(text):
    res = routing.route(text, RC)
    sel = routing.select_groups(tral, "whatsapp", {m.id for m in res.matched},
                                target=10, rng=random.Random(0), cursors={},
                                pool_key="t")
    return any(x.group_id == "tral@g.us" for x in sel)


check("трал доходит", tral_gets("#заявка нужен трал перевезти экскаватор") is True)
check("шаланда доходит (второй тип)", tral_gets("#заявка нужна шаланда 20 тонн") is True)
check("каток НЕ доходит", tral_gets("#заявка нужен каток") is False)
check("эвакуатор НЕ доходит", tral_gets("#заявка нужен эвакуатор") is False)

print("\n── 6. Чат без профиля по-прежнему добирает всё ──")
check("«Спецтехника Москва» получает заявку на каток",
      any(g.group_id.startswith("o") for g in routing.select_groups(
          tral, "whatsapp", {7}, target=10, rng=random.Random(0), cursors={},
          pool_key="t")))

print("\n── 7. cat_ids(): главный + дополнительные ──")
gr = routing.GroupRef(id=1, platform="whatsapp", group_id="x", category_id=4,
                      extra_cats=(5, 6))
check("собирает все три", gr.cat_ids() == {4, 5, 6})
check("без extra — только главный",
      routing.GroupRef(id=1, platform="whatsapp", group_id="x",
                       category_id=4).cat_ids() == {4})
check("без категорий вовсе — пусто",
      routing.GroupRef(id=1, platform="whatsapp", group_id="x").cat_ids() == set())

print("\n── 8. Края: мусор на входе не должен родить липовую категорию ──")
SHORT = [_Cat(1, "Экскаватор-погрузчик", ["экскаватор", "эп"]),
         _Cat(2, "Фронтальный погрузчик", ["погрузчик", "пп"])]
check("пустое имя → пусто", group_filter.name_categories("", SHORT) == [])
check("None → пусто", group_filter.name_categories(None, SHORT) == [])
check("одни пробелы → пусто", group_filter.name_categories("   ", SHORT) == [])
# «пп» внутри слова «грУППа», «эп» внутри «шЭПтать» — классические ложные срабатывания
# коротких токенов; из-за них в рассылку раньше попадали личные чаты.
check("«ГРУППА» не даёт «пп»", group_filter.name_categories("ГРУППА", SHORT) == [])
check("«шептать» не даёт «эп»", group_filter.name_categories("шептать", SHORT) == [])
check("«ЭП/ПП» даёт оба типа",
      set(group_filter.name_categories("ЭП/ПП", SHORT)) == {1, 2})
check("одна категория разными словами не дублируется",
      group_filter.name_categories("Экскаватор ЭП экскаваторы", SHORT) == [1])

print(f"\nИТОГ: OK={ok} FAIL={fail}")
sys.exit(1 if fail else 0)
