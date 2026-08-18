# -*- coding: utf-8 -*-
"""Тест round-robin ротации выбора групп (портирована из Арконы max_listener._rotate).
Запуск: .venv/Scripts/python.exe tests/test_rotation.py"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from app.engine.routing import GroupRef, select_groups, _rotate

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


# --- _rotate: чистая механика по кругу ---
pool = ["a", "b", "c", "d", "e"]
cur = {}
r1 = _rotate(pool, "k", 2, cur)
r2 = _rotate(pool, "k", 2, cur)
r3 = _rotate(pool, "k", 2, cur)  # перескок через край: e, a
check("_rotate шаг1 = a,b", r1 == ["a", "b"])
check("_rotate шаг2 = c,d", r2 == ["c", "d"])
check("_rotate шаг3 = e,a (по кругу)", r3 == ["e", "a"])
check("_rotate курсор сдвинулся", cur["k"] == 1)
check("_rotate n>len не падает", _rotate(["x"], "z", 9, {}) == ["x"])
check("_rotate пустой пул → []", _rotate([], "z", 3, {}) == [])

# --- select_groups с курсорами: последовательные заявки охватывают весь пул ---
common = [GroupRef(id=i, platform="max", group_id=f"g{i}", category_id=None) for i in range(6)]
cursors = {}
picks = []
for _ in range(3):
    sel = select_groups(common, "max", set(), target=2, cursors=cursors, pool_key="1:max")
    picks.append([g.group_id for g in sel])
flat = [gid for p in picks for gid in p]
check("ротация: 3 заявки×2 = g0..g5 без повторов (полный охват)",
      picks == [["g0", "g1"], ["g2", "g3"], ["g4", "g5"]])
check("ротация: все 6 групп охвачены за цикл", set(flat) == {f"g{i}" for i in range(6)})

# 4-я заявка замыкает круг на начало
sel4 = select_groups(common, "max", set(), target=2, cursors=cursors, pool_key="1:max")
check("ротация: 4-я заявка вернулась к g0,g1", [g.group_id for g in sel4] == ["g0", "g1"])

# --- обратная совместимость: без курсоров работает как раньше (не падает) ---
import random as _r
sel_rnd = select_groups(common, "max", set(), target=3, rng=_r.Random(1))
check("без курсоров: выборка target=3", len(sel_rnd) == 3)

# --- профиль в приоритете, затем добор общими (profile < target) ---
prof = [GroupRef(id=100+i, platform="max", group_id=f"p{i}", category_id=7) for i in range(2)]
mix = prof + common
c2 = {}
s = select_groups(mix, "max", {7}, target=4, cursors=c2, pool_key="1:max")
gids = [g.group_id for g in s]
check("профиль (2) весь вошёл", {"p0", "p1"} <= set(gids))
check("добор общими до target=4", len(gids) == 4 and any(g.startswith("g") for g in gids))

# профиль (4) >= target (3) → берём РОВНО target профильных, общие не добираем.
# ИСПРАВЛЕНО 28.07.2026: раньше тест ждал ВЕСЬ профиль (4 при target=3) — это была
# ошибка порта: лимит «групп на заявку» игнорировался, если профильных больше лимита,
# и заявка уходила в больше групп, чем разрешено (риск бана). В оригинале Арконы
# select_groups_for делает `groups = profile[:target]` — лимит строгий.
prof4 = [GroupRef(id=200+i, platform="max", group_id=f"q{i}", category_id=8) for i in range(4)]
s2 = select_groups(prof4 + common, "max", {8}, target=3, cursors={}, pool_key="1:max")
g2 = [g.group_id for g in s2]
check("профиль≥target → ровно target профильных, без общих",
      len(g2) == 3 and set(g2) <= {"q0","q1","q2","q3"})

print(f"\nИТОГ: OK={ok} FAIL={fail}")
sys.exit(1 if fail else 0)
