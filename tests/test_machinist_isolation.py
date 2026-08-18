# -*- coding: utf-8 -*-
"""Боевой инцидент 04.08: заявка «#машинист ТРЕБУЕТСЯ МАШИНИСТ ЭКСКАВАТОРА...» ушла
в 50 чатов (49 «профильных» по категории «Экскаватор» + 1 спецтех), хотя должна
была уйти СТРОГО в чаты экипажа (их было 8). Причина: is_crew_req добавлял чаты
экипажа КАК БОНУС поверх обычной технической маршрутизации, а не ВМЕСТО неё —
слово «экскаватора» в тексте заявки на человека матчило категорию техники, и
код это не останавливало.

Запуск: .venv/Scripts/python.exe tests/test_machinist_isolation.py"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from app.engine.routing import GroupRef, select_groups, route, CatRef

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


# --- воспроизводим реальный текст заявки и реальные категории ---
cats = [CatRef(5, "Экскаватор", ["экскаватор"]), CatRef(25, "Трактор", ["трактор", "мтз"])]
text = ("#машинист\n⚠️ ТРЕБУЕТСЯ МАШИНИСТ ЭКСКАВАТОРА (НА ГОДЫ, НЕ НА 2 НЕДЕЛИ)\n"
        "Стаж от 5 лет, от 700 руб/час")
res = route(text, cats)
check("route() распознал тег → kind='Машинист'", res.kind == "Машинист")
check("route() ВСЁ РАВНО матчит категорию 'Экскаватор' по слову в тексте "
      "(это нормально — именно поэтому select_groups обязан её ИГНОРИРОВАТЬ для машиниста)",
      any(c.id == 5 for c in res.matched))
matched_ids = {c.id for c in res.matched}

# --- пул групп: 8 экипажа, 65 профильных «Экскаватор», 1 универсальная спецтех ---
groups = []
for i in range(8):
    groups.append(GroupRef(i, "whatsapp", f"crew{i}", is_crew=True))
for i in range(65):
    groups.append(GroupRef(100 + i, "whatsapp", f"exc{i}", category_id=5))
groups.append(GroupRef(999, "whatsapp", "univ", is_universal=True))

sel = select_groups(groups, "whatsapp", matched_ids, target=50, smart=True, is_crew_req=True)
ids = {g.group_id for g in sel}

check("РОВНО 8 групп ушло (все чаты экипажа, не больше)", len(sel) == 8)
check("НИ ОДНОЙ технической 'exc*' группы (был инцидент: 49 штук)",
      not any(gid.startswith("exc") for gid in ids))
check("универсальная группа НЕ участвует в #машинист-рассылке", "univ" not in ids)
check("все 8 — именно crew*", ids == {f"crew{i}" for i in range(8)})

# --- контрольная проверка: обычная заявка (не машинист) по-прежнему НЕ трогает crew ---
sel2 = select_groups(groups, "whatsapp", matched_ids, target=50, smart=True, is_crew_req=False)
ids2 = {g.group_id for g in sel2}
check("обычная заявка: ни одного crew-чата (инцидент 01.08 не вернулся)",
      not any(gid.startswith("crew") for gid in ids2))
check("обычная заявка: технические группы участвуют как обычно", len(sel2) > 0)

# --- лимит (target) соблюдается и для машиниста, если экипажа больше, чем нужно ---
many_crew = [GroupRef(i, "whatsapp", f"crew{i}", is_crew=True) for i in range(30)]
sel3 = select_groups(many_crew, "whatsapp", set(), target=5, smart=True, is_crew_req=True)
check("target соблюдается и для машиниста (5 из 30 экипажных)", len(sel3) == 5)

print(f"\nИТОГ: OK={ok} FAIL={fail}")
sys.exit(1 if fail else 0)
