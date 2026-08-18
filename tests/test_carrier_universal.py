# -*- coding: utf-8 -*-
"""ПЕРЕВОЗЧИКИ ТЕХНИКИ НЕ УНИВЕРСАЛЬНЫЕ. Инцидент 10.08.

Чат «ТРАЛЫ ПЛОЩАДКИ БОРТЫ RF (ПЕРЕВОЗКА СПЕЦТЕХНИКИ И ОБОРУДОВАНИЯ)» получил
флаг «универсальный» из-за слова СПЕЦТЕХНИКИ в скобках. Универсальный чат берёт
заявки всех несовпавших категорий — и в группу тралов пошли катки, миксеры,
илососы, автовышки. Замер на живой базе: 17 попаданий, из них 14 не про трал.
Админ удалил наш номер из группы («~Steel Brothers удалил(-а) вас»).

Слово «спецтехника» у перевозчика означает ГРУЗ, а не сферу чата. Проверяем, что
теперь так и читается — и что реально широкие чаты («АРЕНДА СПЕЦТЕХНИКИ …»)
универсальность сохранили.

Запуск: .venv/Scripts/python.exe tests/test_carrier_universal.py"""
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


# ---------------------------------------------------------------- 1. сам флаг
print("── 1. Перевозчики: «спецтехника» = груз, универсальности нет ──")

CARRIERS = [
    "ТРАЛЫ ПЛОЩАДКИ БОРТЫ RF (ПЕРЕВОЗКА СПЕЦТЕХНИКИ И ОБОРУДОВАНИЯ)",
    "Площадки тралы (перевозка спецтехники) спецтехника",
    "🚨Эвакуатор для спецтехники. Заявки Москва и регионы",
    "Перевозка спецтехники негабарит РФ",
    "Автовоз / перевозка спецтехники по России",
    "НИЗКОРАМНЫЕ ТРАЛЫ — аренда спецтехники под перевозку",
]
for t in CARRIERS:
    check(f"не универсальный: {t[:52]}",
          group_filter.is_universal_name(t.lower()) is False)

print("\n── 2. Настоящие «любая техника» универсальность сохранили ──")
REAL_UNIVERSAL = [
    "УСЛУГИ АРЕНДА СПЕЦТЕХНИКИ САМОСВАЛ ЭКСКАВАТОР /24.",
    "АРЕНДА СПЕЦТЕХНИКИ ГРУЗОПЕРЕВОЗКИ",
    "Спецтехника Москва",
    "Шаланды,манипуляторы,экскаваторы погрузчики,спецтехника. Питер",
    "ДЕЛОВАЯ ЗАКАЗ СПЕЦТЕХНИКИ САМОСВАЛ МОСКВА И ОБЛАСТИ",
    "Заявки на любую технику 🚜",
    "🚛САМОСВАЛ 🚛СПЕЦТЕХНИКА",
]
for t in REAL_UNIVERSAL:
    check(f"универсальный: {t[:52]}",
          group_filter.is_universal_name(t.lower()) is True)

# ------------------------------------------------- 3. категория не потерялась
print("\n── 3. Перевозчик остаётся профильным (свою категорию не теряет) ──")
CATS = [
    _Cat(55, "Трал / негабарит",
         ["трал", "низкорам", "негабарит", "перевозка техник", "автотрал"]),
    _Cat(63, "Эвакуатор", ["эвакуатор"]),
    _Cat(51, "Экскаватор", ["экскаватор", "экскав"]),
    _Cat(60, "Каток", ["каток"]),
]
check("траловый чат → категория «Трал / негабарит»",
      group_filter.classify_name(CARRIERS[0], CATS) == 55)
check("эвакуаторный чат → категория «Эвакуатор»",
      group_filter.classify_name(CARRIERS[2], CATS) == 63)

# ------------------------------------------------------ 4. сквозь маршрутизацию
print("\n── 4. Сквозь маршрутизацию: чужая заявка в траловый чат не идёт ──")
TRAL = "120363321056553825@g.us"


def make_groups(universal: bool):
    """Траловый чат + 3 общих добор-чата, чтобы пул был непустой."""
    g = [routing.GroupRef(id=1, platform="whatsapp", group_id=TRAL,
                          title=CARRIERS[0], category_id=55, account_id=10,
                          is_universal=universal)]
    for i in range(2, 5):
        g.append(routing.GroupRef(id=i, platform="whatsapp", group_id=f"c{i}@g.us",
                                  title=f"Спецтехника Москва {i}", category_id=None,
                                  account_id=10, is_universal=True))
    return g


rcats = [routing.CatRef(c.id, c.name, c.keywords) for c in CATS]


def hits(text, groups):
    res = routing.route(text, rcats)
    assert res, f"нет маршрута: {text}"
    mids = {m.id for m in res.matched}
    chosen = routing.select_groups(groups, "whatsapp", mids, target=10,
                                   rng=random.Random(0), cursors={}, pool_key="t")
    return any(x.group_id == TRAL for x in chosen)


# было: флаг стоит → чужая заявка попадает (это и есть воспроизведение инцидента)
check("ВОСПРОИЗВЕДЕНИЕ: с флагом заявка на каток попадала в тралы",
      hits("#заявка нужен каток на объект завтра", make_groups(True)) is True)
# стало: флага нет → не попадает
check("после фикса заявка на каток в тралы НЕ идёт",
      hits("#заявка нужен каток на объект завтра", make_groups(False)) is False)
check("после фикса заявка на экскаватор в тралы НЕ идёт",
      hits("#заявка нужен экскаватор на смену", make_groups(False)) is False)
# профильное по-прежнему доходит
check("заявка НА ТРАЛ по-прежнему доходит",
      hits("#заявка нужен трал перевезти экскаватор в Тверь",
           make_groups(False)) is True)

# ------------------------------------------------------------- 5. classify_groups
print("\n── 5. Импорт групп: перевозчик не попадает в список универсальных ──")
res = group_filter.classify_groups(
    [{"group_id": TRAL, "title": CARRIERS[0]},
     {"group_id": "u@g.us", "title": "АРЕНДА СПЕЦТЕХНИКИ ГРУЗОПЕРЕВОЗКИ"}],
    CATS)
uni_ids = [gid for gid, _ in res["universal"]]
check("тралового чата нет среди универсальных", TRAL not in uni_ids)
check("широкий чат среди универсальных есть", "u@g.us" in uni_ids)
check("траловый чат попал в профильные (spec)",
      any(gid == TRAL and cid == 55 for gid, _, cid in res["spec"]))

# --------------------------------------------------- 6. регресс прежних правил
print("\n── 6. Регресс: прежние пулы не поехали ──")
check("чат машинистов остался crew",
      group_filter.classify_name("Экипаж (машинисты)", CATS) == "crew")
check("ЧС-чат остался blacklist",
      group_filter.classify_name("Чёрный список кидал", CATS) == "blacklist")
check("«свободная техника» осталась free",
      group_filter.classify_name("Свободная техника МО", CATS) == "free")
check("личный чат по-прежнему drop",
      group_filter.classify_name("День рождения Кати", CATS) == "drop")
# «трал» в CARRIER_NAME не должен глушить чат машинистов-тральщиков
check("«Тральщики вакансии» остался crew (люди важнее перевозки)",
      group_filter.classify_name("Тральщики вакансии Москва", CATS) == "crew")

print(f"\nИТОГ: OK={ok} FAIL={fail}")
sys.exit(1 if fail else 0)
