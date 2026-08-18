# -*- coding: utf-8 -*-
"""Лестница активности: живой ОБЩИЙ чат ценнее мёртвого профильного.

Порядок ступеней (по просьбе заказчика 29.07):
  профиль >=50 → общие >=50 → профиль 25..50 → общие 25..50 →
  профиль 15..25 → общие 15..25 → профиль остальные → общие остальные.
Запуск: .venv/Scripts/python.exe tests/test_ladder.py
"""
import sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.engine.routing import GroupRef, select_groups, parse_ladder, DEFAULT_LADDER

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


CAT = 1
LADDER = [50, 25, 15]


_ids = {}


def g(gid, cat=None):
    _ids.setdefault(gid, len(_ids) + 1)
    return GroupRef(id=_ids[gid], platform="max", group_id=str(gid),
                    title=f"чат {gid}", category_id=cat)


def titles(sel):
    return [x.group_id for x in sel]


def main():
    # ── 1. Ключевой сценарий заказчика: профильные мёртвые, общие живые ──
    groups = [
        g("p_dead1", CAT), g("p_dead2", CAT),      # профильные, 2 сообщения в день
        g("c_hot1"), g("c_hot2"),                   # общие, 80 сообщений в день
    ]
    act = {"p_dead1": 2, "p_dead2": 2, "c_hot1": 80, "c_hot2": 90}
    sel = select_groups(groups, "max", {CAT}, target=2, activity=act, ladder=LADDER,
                        cursors={}, pool_key="t")
    check("живые ОБЩИЕ обгоняют мёртвые профильные",
          set(titles(sel)) == {"c_hot1", "c_hot2"})

    # ── 2. Профильные живые идут первыми (профиль не потерял приоритет) ──
    act2 = {"p_hot": 60, "c_hot": 90}
    sel = select_groups([g("p_hot", CAT), g("c_hot")], "max", {CAT}, target=1,
                        activity=act2, ladder=LADDER, cursors={}, pool_key="t")
    check("на одной ступени профильный идёт раньше общего", titles(sel) == ["p_hot"])

    # ── 3. Полный порядок ступеней ──
    pool = [
        g("p50", CAT), g("c50"), g("p25", CAT), g("c25"),
        g("p15", CAT), g("c15"), g("p0", CAT), g("c0"),
    ]
    act3 = {"p50": 70, "c50": 55, "p25": 30, "c25": 26,
            "p15": 20, "c15": 16, "p0": 1, "c0": 0}
    sel = select_groups(pool, "max", {CAT}, target=8, activity=act3, ladder=LADDER,
                        cursors={}, pool_key="t")
    check("порядок ступеней профиль→общие на каждой ступени",
          titles(sel) == ["p50", "c50", "p25", "c25", "p15", "c15", "p0", "c0"])

    # ── 4. Лимит target соблюдается строго ──
    sel = select_groups(pool, "max", {CAT}, target=3, activity=act3, ladder=LADDER,
                        cursors={}, pool_key="t")
    check("target=3 → ровно 3 группы, самые живые",
          titles(sel) == ["p50", "c50", "p25"])

    # ── 5. Внутри ступени — по убыванию активности ──
    pool5 = [g("a", CAT), g("b", CAT), g("c", CAT)]
    act5 = {"a": 51, "b": 99, "c": 70}
    sel = select_groups(pool5, "max", {CAT}, target=3, activity=act5, ladder=LADDER,
                        cursors={}, pool_key="t")
    check("внутри ступени сортировка по убыванию", titles(sel) == ["b", "c", "a"])

    # ── 6. Группы без статистики не теряются — они в последней ступени ──
    pool6 = [g("known", CAT), g("nostat", CAT)]
    sel = select_groups(pool6, "max", {CAT}, target=2, activity={"known": 60},
                        ladder=LADDER, cursors={}, pool_key="t")
    check("чат без статистики не выпадает, но идёт последним",
          titles(sel) == ["known", "nostat"])

    # ── 7. Совсем нет статистики (свежий аккаунт) — рассылка работает ──
    sel = select_groups(pool6, "max", {CAT}, target=2, activity={}, ladder=LADDER,
                        cursors={}, pool_key="t")
    check("без статистики вообще рассылка не останавливается", len(sel) == 2)

    # ── 8. Граница ступени: ровно 50 — верхняя ступень, 49.9 — следующая ──
    pool8 = [g("edge50", CAT), g("edge49"), ]
    sel = select_groups(pool8, "max", {CAT}, target=2,
                        activity={"edge50": 50, "edge49": 49.9},
                        ladder=LADDER, cursors={}, pool_key="t")
    check("порог включающий: ровно 50 попадает в верхнюю ступень",
          titles(sel) == ["edge50", "edge49"])

    # ── 9. Ротация: вторая заявка идёт в ДРУГИЕ чаты той же ступени ──
    pool9 = [g(f"h{i}") for i in range(6)]
    act9 = {f"h{i}": 60 for i in range(6)}
    cur = {}
    s1 = select_groups(pool9, "max", set(), target=2, activity=act9, ladder=LADDER,
                       cursors=cur, pool_key="t")
    s2 = select_groups(pool9, "max", set(), target=2, activity=act9, ladder=LADDER,
                       cursors=cur, pool_key="t")
    check("ротация внутри ступени: заявки не бьют в одни и те же чаты",
          not (set(titles(s1)) & set(titles(s2))))

    # ── 10. Отсев мёртвых работает вместе с лестницей ──
    sel = select_groups([g("alive", CAT), g("dead", CAT)], "max", {CAT}, target=5,
                        activity={"alive": 60, "dead": 1}, ladder=LADDER,
                        dead_max_per_day=3, cursors={}, pool_key="t")
    check("dead_max_per_day исключает мёртвый чат совсем", titles(sel) == ["alive"])

    # ── 11. Без лестницы — прежнее поведение (профильные раньше общих) ──
    sel = select_groups(groups, "max", {CAT}, target=2, activity=act,
                        active_min_profile=50, active_min_common=100,
                        ladder=None, cursors={}, pool_key="t")
    check("старое поведение сохранено при ladder=None",
          set(titles(sel)) == {"p_dead1", "p_dead2"})

    # ── 12. Разбор настройки ──
    check("парсинг '50,25,15'", parse_ladder("50,25,15") == [50.0, 25.0, 15.0])
    check("порядок нормализуется по убыванию", parse_ladder("15,50,25") == [50.0, 25.0, 15.0])
    check("мусор → значения по умолчанию", parse_ladder("абв") == list(DEFAULT_LADDER))
    check("пусто → значения по умолчанию", parse_ladder("") == list(DEFAULT_LADDER))
    check("дубли схлопываются", parse_ladder("50,50,25") == [50.0, 25.0])
    check("ноль и минус отбрасываются", parse_ladder("50,0,-3") == [50.0])
    check("список тоже принимается", parse_ladder([25, 50]) == [50.0, 25.0])

    # ── 13. «Свободная техника» лестницей не трогается ──
    free = GroupRef(id=99, platform="max", group_id="free", is_free_tech=True)
    sel = select_groups([free, g("p", CAT)], "max", {CAT}, target=1, is_free=True,
                        activity={}, ladder=LADDER, cursors={}, pool_key="t")
    check("свободная техника уходит в свой чат без лестницы", titles(sel) == ["free"])

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    main()
