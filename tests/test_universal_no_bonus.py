# -*- coding: utf-8 -*-
"""Просьба Анара 04.08: универсальные группы («Спецтехника», «Аренда техники») —
БЕЗ бонуса сверх лимита. Сколько групп на заявку настроено, столько и уходит:
сначала профильные, не хватило — добор из общих (куда теперь входят и
универсальные). Раньше universal-группы шли ДОПОЛНИТЕЛЬНО к target (инцидент:
target=20, но заявка ушла в 40 — 20 профиль+общие и ещё 20 универсальных сверху).

Запуск: .venv/Scripts/python.exe tests/test_universal_no_bonus.py"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from app.engine.routing import GroupRef, select_groups

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


# 15 профильных («Самосвал», category_id=1), 30 универсальных («Спецтехника»,
# без своей категории), 10 обычных общих (тоже без категории, не универсальных).
groups = []
for i in range(15):
    groups.append(GroupRef(i, "whatsapp", f"prof{i}", category_id=1))
for i in range(30):
    groups.append(GroupRef(100 + i, "whatsapp", f"univ{i}", is_universal=True))
for i in range(10):
    groups.append(GroupRef(200 + i, "whatsapp", f"common{i}"))

sel = select_groups(groups, "whatsapp", {1}, target=20, smart=True)
check("итого РОВНО 20 (target соблюдён строго, без бонуса)", len(sel) == 20)
check("не 15+20=35 и не 15+30=45 (старое поведение с бонусом)",
      len(sel) not in (35, 45))

ids = {g.group_id for g in sel}
prof_taken = sum(1 for gid in ids if gid.startswith("prof"))
check("все 15 профильных вошли (профиль приоритетнее добора)", prof_taken == 15)
check("добор 5 из общих+универсальных на оставшееся место",
      len(sel) - prof_taken == 5)

# --- если профильных группа МЕНЬШЕ лимита — добор точно дополняет до target ---
groups2 = []
for i in range(34):
    groups2.append(GroupRef(i, "whatsapp", f"prof{i}", category_id=1))
for i in range(50):
    groups2.append(GroupRef(100 + i, "whatsapp", f"univ{i}", is_universal=True))
sel2 = select_groups(groups2, "whatsapp", {1}, target=40, smart=True)
check("пример из переписки: 34 профильных + добор 6 из общих = 40 ровно",
      len(sel2) == 40)
ids2 = {g.group_id for g in sel2}
prof2 = sum(1 for gid in ids2 if gid.startswith("prof"))
check("все 34 профильных вошли", prof2 == 34)
check("добор ровно 6 (не 50 универсальных сверху)", len(sel2) - prof2 == 6)

# --- группа И профильная, И универсальная одновременно — считается профильной,
#     не выпадает и не дублируется ---
dual = GroupRef(999, "whatsapp", "dual", category_id=1, is_universal=True)
sel3 = select_groups([dual], "whatsapp", {1}, target=1, smart=True)
check("профильная+универсальная одновременно: попадает (как профильная)",
      len(sel3) == 1 and sel3[0].group_id == "dual")

# --- универсальная группа С category_id ДРУГОЙ категории (не совпал текущий
#     запрос) — всё равно участвует как добор, а не выпадает совсем ---
other_cat_universal = GroupRef(998, "whatsapp", "other_cat_univ",
                               category_id=2, is_universal=True)
sel4 = select_groups([other_cat_universal], "whatsapp", {1}, target=5, smart=True)
check("универсальная чужой категории всё равно доступна как добор",
      len(sel4) == 1)

# --- РАНДОМНЫЙ режим (smart=False) — не затронут (universal и так был частью
#     единого пула в этом режиме, до сегодняшнего фикса это не менялось) ---
sel5 = select_groups(groups, "whatsapp", {1}, target=20, smart=False)
check("рандомный режим: target тоже соблюдён строго", len(sel5) == 20)

print(f"\nИТОГ: OK={ok} FAIL={fail}")
sys.exit(1 if fail else 0)
