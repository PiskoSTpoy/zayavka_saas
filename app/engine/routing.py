# -*- coding: utf-8 -*-
"""
Ядро маршрутизации заявок — чистая логика (без БД и сети), портировано из
референс-`max_listener.py` и параметризовано под тенанта.

Задача: по тексту заявки определить типы техники (категории) и выбрать группы-
получатели на каждой платформе так, чтобы:
  • заявка шла в «профильные» группы своих категорий + добор из «общих»;
  • одна заявка не попадала в одну и ту же группу дважды (дедуп между аккаунтами);
  • объём рассылки был ограничен (анти-бан) и слегка рандомизирован.

Работает с простыми структурами (dataclass GroupRef / CatRef), поэтому легко
тестируется и не зависит от ORM.
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass, field

# Теги-триггеры. Всё, что помечено тегом, уходит в рассылку; текст тега вырезаем,
# чтобы партнёры не видели «служебку».
#   #заявка          — нужна техника (основной поток)
#   #свободно        — своя техника простаивает, предлагаем
#   #машинист        — нужен человек (машинист/оператор/водитель)
#   #чс              — жалоба/пробивка контрагента. Идёт ТОЛЬКО в группы чёрного
#                      списка и НИКОГДА в обычные чаты спецтехники.
#   #общий           — модификатор (просьба 04.08): комбинируется с любым из тегов
#                      выше и форсирует рассылку ПО ВСЕМ подключённым аккаунтам
#                      КОМАНДЫ (не только автора) на ЭТУ ОДНУ заявку — независимо
#                      от тенантского тумблера «во все чаты» (тот — навсегда,
#                      этот — разово). Владельцу тег доступен всегда; менеджеру —
#                      только если владелец разрешил в настройках (см. manager.py
#                      handle_request и repo.get_allow_manager_common).
HASHTAG_RE = re.compile(r"#\s*заяв\w*", re.IGNORECASE)
FREE_RE = re.compile(r"#\s*свободн\w*", re.IGNORECASE)
MACHINIST_RE = re.compile(r"#\s*машинист\w*", re.IGNORECASE)
CHS_RE = re.compile(r"#\s*чс\b|#\s*чёрный\w*|#\s*черный\w*", re.IGNORECASE)

# ПОИСК ЧЕЛОВЕКА, А НЕ ТЕХНИКИ — распознаём по тексту, даже без тега #машинист.
#
# Боевой инцидент 10.08: менеджер отправил «Машиниста в тралах вы искали» как
# обычную заявку. Система увидела слово «трал», определила категорию техники и
# разослала по чатам тралов — там ищут МАШИНЫ, а не людей. Админ предупредил
# «в следующий раз удаление», и клиента из группы выгнали.
#
# Тег #машинист для этого и существует (уходит строго в чаты людей), но человек
# про него забывает. Поэтому предупреждаем ДО отправки — вылет из группы стоит
# дороже одного лишнего вопроса.
_PEOPLE_WORDS = re.compile(
    r"(?<![а-яё])("
    r"машинист\w*|водител\w*|экскаваторщик\w*|крановщик\w*|стропальщик\w*|"
    r"тракторист\w*|бульдозерист\w*|оператор\w+\s+(?:погрузчик|экскаватор)\w*|"
    r"ваканси\w*|резюме|соискател\w*|трудоустройств\w*"
    r")", re.IGNORECASE)
_HIRING_WORDS = re.compile(
    r"(?<![а-яё])("
    # «искал\w*» — из боевого текста «Машиниста в тралах вы искали»: без него
    # ровно тот случай, ради которого писалась проверка, не срабатывал.
    r"требуется|требуются|ищем|ищу|искал\w*|ищет\w*|нужен|нужны|нужна|вакансия|на работу|"
    r"з/?п|зарплат\w*|оклад|смена от|опыт от|официальн\w+\s+трудоустройств\w*"
    r")", re.IGNORECASE)


def looks_like_hiring(text: str) -> bool:
    """Похоже, что ищут ЧЕЛОВЕКА (а не технику) и тег #машинист забыли.

    Оба признака обязательны: одно слово «машинист» встречается и в обычных
    заявках («нужен экскаватор с машинистом»), поэтому нужен ещё и явный
    наём-контекст («требуется», «з/п», «на работу»).
    """
    t = text or ""
    return bool(_PEOPLE_WORDS.search(t)) and bool(_HIRING_WORDS.search(t))
COMMON_RE = re.compile(r"#\s*общ\w*", re.IGNORECASE)


def _kw_matches(kw: str, low: str) -> bool:
    """Матч ключевого слова по ЛЕВОЙ границе слова (как ai_reply.kw_matches в
    оригинале) — чтобы 'кран' не срабатывал внутри 'экран', 'трал' в 'центральный'.

    КОРОТКИЕ токены («эп», «фп», «кму») проверяем по ОБЕИМ границам: иначе «эп»
    ловится в «эпоксидная», «эпицентр», и заявка уходит не в ту категорию."""
    kw = (kw or "").strip().lower()
    if not kw:
        return False
    if len(kw) <= 3:
        return re.search(r"(?<![а-яёa-z0-9])" + re.escape(kw) + r"(?![а-яёa-z0-9])",
                         low) is not None
    return re.search(r"(?<![а-яёa-z0-9])" + re.escape(kw), low) is not None
PHONE_RE = re.compile(r"(?:\+7|\b8|\b7)[\s.\-()]*\d{3}[\s.\-()]*\d{3}[\s.\-()]*\d{2}[\s.\-()]*\d{2}")


@dataclass
class CatRef:
    id: int
    name: str
    keywords: list[str]


@dataclass
class GroupRef:
    id: int
    platform: str
    group_id: str
    title: str = ""
    category_id: int | None = None   # None → общий пул
    # Остальные типы техники из названия чата («ТРАЛЫ ШАЛАНДЫ» → трал + шаланда).
    # Без них чат с перечислением получал заявки только по первому типу.
    extra_cats: tuple[int, ...] = ()
    account_id: int | None = None
    is_free_tech: bool = False
    is_universal: bool = False       # «Спецтехника Москва» — участвует как добор наравне с общими (не бонус)
    is_blacklist: bool = False       # ЧС-чат — только сообщения с тегом #чс
    is_crew: bool = False            # чат экипажа/машинистов — только тег #машинист

    def cat_ids(self) -> set[int]:
        """Все типы техники чата: главный + остальные из названия."""
        out = set(self.extra_cats or ())
        if self.category_id is not None:
            out.add(self.category_id)
        return out


@dataclass
class RouteResult:
    kind: str                        # "Заявка" | "Свободная техника"
    clean_text: str                  # текст без служебных тегов
    matched: list[CatRef] = field(default_factory=list)
    contact: str = ""                # телефон из текста, если есть
    common: bool = False             # стоял тег #общий (просьба 04.08)


# ------------------------------- разбор текста --------------------------------
def classify(text: str) -> tuple[bool, bool]:
    """(is_zayavka, is_free) — какие теги стоят. Совместимость: старый вызов на два
    значения. Полный разбор с новыми тегами — classify_all()."""
    return bool(HASHTAG_RE.search(text or "")), bool(FREE_RE.search(text or ""))


def classify_all(text: str) -> dict:
    """Какие теги стоят в сообщении: {zayavka, free, machinist, chs, common}."""
    t = text or ""
    return {
        "zayavka": bool(HASHTAG_RE.search(t)),
        "free": bool(FREE_RE.search(t)),
        "machinist": bool(MACHINIST_RE.search(t)),
        "chs": bool(CHS_RE.search(t)),
        "common": bool(COMMON_RE.search(t)),
    }


def strip_tags(text: str) -> str:
    """Убрать служебные теги ИЗ ТЕКСТА РАССЫЛКИ. Партнёры не должны видеть ни #заявка,
    ни следов его удаления (двойные пробелы/пустые строки) — иначе «палит» бота."""
    out = COMMON_RE.sub("", CHS_RE.sub("", MACHINIST_RE.sub("", FREE_RE.sub("", HASHTAG_RE.sub("", text or "")))))
    out = re.sub(r"[ \t]{2,}", " ", out)      # схлопнуть двойные пробелы от вырезанного тега
    out = re.sub(r"[ \t]+\n", "\n", out)      # пробелы перед переводом строки
    out = re.sub(r"\n[ \t]+", "\n", out)      # пробелы в начале строки (после тега в начале)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out


def detect_categories(text: str, categories: list[CatRef]) -> list[CatRef]:
    """Категории, чьё хоть одно ключевое слово встречается в тексте (по границе слова)."""
    low = (text or "").lower()
    out = []
    for c in categories:
        for kw in c.keywords:
            if _kw_matches(kw, low):
                out.append(c)
                break
    return out


def route(text: str, categories: list[CatRef]) -> RouteResult | None:
    """Полный разбор входящего сообщения. None → не заявка (нет тегов).

    Приоритет тегов: ЧС выше всех, дальше Машинист и Свободная техника — если
    человек пометил сообщение как жалобу или указал специальный тег, оно не
    должно случайно улететь не в тот адрес из-за второго тега рядом.

    БЕЗУСЛОВНО — раньше «Машинист»/«Свободная техника» побеждали только если
    #заявка ОТСУТСТВОВАЛ (`tags["free"] and not tags["zayavka"]`), а #чс — нет.
    Разбор 17.08 (жалоба «свободная техника попадает в профильные чаты, а не
    по свободной»): менеджер часто копирует шаблон с уже вписанным #заявка и
    просто ДОПИСЫВАЕТ #свободно рядом, не убирая первый тег. При обоих тегах
    сразу kind скатывался в generic «Заявка» — is_free/is_crew в manager.py
    (res.kind == "Свободная техника"/"Машинист") оказывались False, и сообщение
    уходило в профильные/категорийные чаты вместо предназначенных «свободная
    техника»/экипажа. #чс тот же баг не ловил именно потому, что для него
    условия «and not zayavka» никогда не было — специальный тег и обязан
    побеждать общий, независимо от того, что ещё стоит рядом."""
    tags = classify_all(text)
    if not any(tags.values()):
        return None
    if tags["chs"]:
        kind = "ЧС"
    elif tags["machinist"]:
        kind = "Машинист"
    elif tags["free"]:
        kind = "Свободная техника"
    else:
        kind = "Заявка"
    matched = detect_categories(text, categories)
    m = PHONE_RE.search(text or "")
    return RouteResult(
        kind=kind,
        clean_text=strip_tags(text),
        matched=matched,
        contact=(m.group(0).strip() if m else ""),
        common=tags["common"],
    )


# --------------------------- фильтр чата-источника ----------------------------
def accept_from_source(chat_id, source_ids, match_abs: bool = False) -> bool:
    """Принимать ли сообщение как заявку: True ТОЛЬКО если chat_id — настроенный источник.

    FAIL-CLOSED: пустой список источников → False (ничего не принимаем). Раньше пустой
    фильтр трактовался как «слушать все чаты», из-за чего сообщение с тегом в ЛЮБОЙ
    группе аккаунта уходило в рассылку по сотням чужих групп.

    match_abs=True — сравнивать по abs() (MAX: id группы отрицательный, при ручном
    вводе минус может потеряться).
    """
    if not source_ids:
        return False
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return False
    try:
        ids = {int(s) for s in source_ids}
    except (TypeError, ValueError):
        return False
    if match_abs:
        return abs(cid) in {abs(s) for s in ids}
    return cid in ids


# ------------------------------ выбор групп -----------------------------------
def _rotate(pool: list[GroupRef], key: str, n: int, cursors: dict) -> list[GroupRef]:
    """Round-robin: берёт следующие n групп из пула ПО КРУГУ и сдвигает позицию —
    так последовательные заявки охватывают ВЕСЬ пул, а не бьют в одни и те же группы
    (портировано из max_listener._rotate). Порядок pool должен быть стабильным."""
    if not pool:
        return []
    n = min(n, len(pool))
    start = cursors.get(key, 0) % len(pool)
    picked = [pool[(start + i) % len(pool)] for i in range(n)]
    cursors[key] = (start + n) % len(pool)
    return picked


DEFAULT_LADDER = (50.0, 25.0, 15.0)


def parse_ladder(raw) -> list[float]:
    """"50,25,15" → [50.0, 25.0, 15.0]. Мусор и пустое → значения по умолчанию."""
    if isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        items = [x for x in str(raw or "").replace(";", ",").split(",")]
    out: list[float] = []
    for x in items:
        try:
            v = float(str(x).strip())
        except (TypeError, ValueError):
            continue
        if v > 0:
            out.append(v)
    if not out:
        return list(DEFAULT_LADDER)
    return sorted(set(out), reverse=True)


def _tier(pool: list[GroupRef], activity: dict, lo: float, hi: float) -> list[GroupRef]:
    """Группы с активностью в диапазоне [lo, hi), по убыванию активности."""
    sel = [g for g in pool if lo <= activity.get(g.group_id, 0.0) < hi]
    sel.sort(key=lambda g: activity.get(g.group_id, 0.0), reverse=True)
    return sel


def _split_by_activity(pool: list[GroupRef], activity: dict, threshold: float):
    """Разделить пул на (активные, остальные). Активные — те, где среднее число
    сообщений в сутки >= threshold; внутри тира сортировка по убыванию активности.

    Смысл: заявка должна уходить в первую очередь в ЖИВЫЕ чаты, где её увидят,
    а не в мёртвые. Группы без данных активности считаются неактивными (0), но
    НЕ выбрасываются — они попадут во второй тир и получат заявки, когда
    активных не хватило (и заодно накопят статистику)."""
    if not activity or threshold <= 0:
        return list(pool), []
    act, rest = [], []
    for g in pool:
        (act if activity.get(g.group_id, 0.0) >= threshold else rest).append(g)
    act.sort(key=lambda g: activity.get(g.group_id, 0.0), reverse=True)
    rest.sort(key=lambda g: activity.get(g.group_id, 0.0), reverse=True)
    return act, rest


def select_groups(
    groups: list[GroupRef],
    platform: str,
    matched_category_ids: set[int],
    *,
    target: int,
    exclude_group_ids: set[str] | None = None,
    is_free: bool = False,
    is_chs: bool = False,
    is_crew_req: bool = False,
    rng: random.Random | None = None,
    cursors: dict | None = None,
    pool_key: str = "",
    activity: dict | None = None,
    active_min_profile: float = 0,
    active_min_common: float = 0,
    dead_max_per_day: float = 0,
    ladder: list[float] | None = None,
    restrict: str = "both",
    smart: bool = True,
) -> list[GroupRef]:
    """Выбрать группы платформы для рассылки.

    is_free=True  → только группы is_free_tech (во все, без лимита/категорий).
    иначе         → профильные (совпавшие категории) + добор из общих (category_id
                    None) до target, с исключением уже занятых (дедуп между
                    аккаунтами/платформами вызывающей стороной).

    Способ выборки:
      • cursors is not None → round-robin ротация по пулам (как в Арконе): курсоры
        (позиция по каждому пулу) хранятся вызывающей стороной и обновляются здесь;
      • cursors is None      → случайная выборка (rng) — обратная совместимость/тесты.
    """
    rng = rng or random
    exclude = set(exclude_group_ids or set())
    pool = [g for g in groups if g.platform == platform and g.group_id not in exclude]

    # ОТСЕВ МЁРТВЫХ: если по группе НАКОПЛЕНА статистика и она ниже порога — не шлём
    # туда вообще (а не просто ставим в конец очереди). Группы без статистики не
    # трогаем: свежие чаты не должны отваливаться из-за отсутствия наблюдений.
    if dead_max_per_day and activity:
        pool = [g for g in pool
                if g.group_id not in activity or activity[g.group_id] >= dead_max_per_day]

    # ЧС: сообщение-жалоба уходит ТОЛЬКО в чаты чёрного списка и никуда больше.
    if is_chs:
        return [g for g in pool if g.is_blacklist]

    # Во ВСЕХ остальных случаях ЧС-чаты исключены: заявки на технику туда не шлём.
    pool = [g for g in pool if not g.is_blacklist]

    # ЭКИПАЖ/МАШИНИСТЫ — своя ИЗОЛИРОВАННАЯ пара направлений, симметрично в обе
    # стороны. Ищем ТЕХНИКУ (#заявка/#свободно) — чаты экипажа исключены ПОЛНОСТЬЮ из
    # pool здесь же, ниже (инцидент 01.08, заявка на экскаватор-погрузчик улетела в
    # «Экипаж»). Ищем ЧЕЛОВЕКА (#машинист) — сохраняем список для короткого возврата
    # чуть ниже (после того как определён _take), и НИКУДА, КРОМЕ экипажа (инцидент
    # 04.08: «#машинист … экскаватора» матчило категорию «Экскаватор» по слову в
    # тексте и уходило В ДОБАВОК в 49 обычных технических чатов — а должно строго в
    # 8 чатов экипажа, не размываясь по спецтеху).
    crew = [g for g in pool if g.is_crew]
    pool = [g for g in pool if not g.is_crew]

    if is_free:
        return [g for g in pool if g.is_free_tech]

    # обычная заявка: свободные-чаты не трогаем
    pool = [g for g in pool if not g.is_free_tech]
    if smart:
        # УМНЫЙ режим: профильные (совпавшие категории) + добор из общих.
        # УНИВЕРСАЛЬНЫЕ чаты («Спецтехника», «Аренда техники» — там ищут ЛЮБУЮ
        # технику) участвуют как ДОБОР наравне с обычными общими: сколько групп на
        # заявку выбрано, столько и уходит, БЕЗ бонуса сверху (просьба 04.08 — раньше
        # они шли ДОПОЛНИТЕЛЬНО к лимиту, отсюда 40 вместо настроенных 20). Группа,
        # которая одновременно и профильная, и универсальная («Экскаваторы и
        # спецтехника СПб» при заявке на экскаватор), остаётся профильной — она уже
        # точно по делу, «универсальность» тут ничего не меняет.
        # Профиль — по ЛЮБОМУ из типов, названных в заголовке чата. «Аренда Кранов,
        # Автовышек, Манипуляторов» обязан получать все три, а не только первый:
        # раньше два из трёх проходили мимо молча (115 таких чатов на живой базе).
        profile = [g for g in pool if g.cat_ids() & matched_category_ids]
        # Добор — чаты БЕЗ своего профиля: либо категория не определилась вовсе,
        # либо чат сам заявил «беру любую технику». Профильный чат в добор не
        # попадает: он получает своё и ничего сверх (требование владельца 11.08).
        common = [g for g in pool if not g.cat_ids() or g.is_universal]
    else:
        # РАНДОМНЫЙ режим (как просит заказчик): категории НЕ учитываем — весь пул
        # групп как один, ротация/добор по ВСЕМ группам без привязки к типу техники.
        profile = []
        common = pool
    # restrict — для ГЛОБАЛЬНОГО лимита в два прохода: сначала профильные по всем
    # аккаунтам ("profile"), потом добор общими ("common"). Так профильный чат не
    # вытесняется общим из-за порядка обработки аккаунтов/каналов.
    if restrict == "profile":
        common = []
    elif restrict == "common":
        profile = []

    chosen: list[GroupRef] = []
    seen: set[str] = set()

    def _take(src: list[GroupRef], n: int, ckey: str):
        if n <= 0 or not src:
            return
        if cursors is not None:
            picks = _rotate(src, ckey, n, cursors)
        else:
            picks = src if len(src) <= n else rng.sample(src, n)
        for g in picks:
            if g.group_id not in seen:
                seen.add(g.group_id)
                chosen.append(g)

    # #машинист — ТОЛЬКО чаты экипажа, возвращаем сразу и НЕ идём дальше к
    # профилю/общим/лестнице активности (см. пояснение у извлечения crew выше).
    if is_crew_req:
        _take(crew, target if target > 0 else len(crew), f"{pool_key}:crew")
        return chosen

    act = activity or {}
    # Курсор профиля — ОТДЕЛЬНЫЙ НА КАТЕГОРИЮ. Раньше ключ не содержал категорию, и
    # заявка по мелкой категории (6 групп) схлопывала общий курсор в 0..5 — после неё
    # заявки по крупной категории (60 групп) вечно стартовали с начала, и хвост пула
    # не получал заявок вообще.
    cat_key = ",".join(str(c) for c in sorted(matched_category_ids)) or "nocat"

    if ladder:
        # ЛЕСТНИЦА ПО АКТИВНОСТИ (как просил заказчик).
        # На каждой ступени сначала профильные, потом общие — и только когда обе
        # исчерпаны, спускаемся ступенькой ниже:
        #   профиль >=50 → общие >=50 → профиль 25..50 → общие 25..50 →
        #   профиль 15..25 → общие 15..25 → профиль остальные → общие остальные.
        # Смысл: живой общий чат ценнее мёртвого профильного — заявку там реально
        # увидят. Раньше порядок был «все профильные, потом общие», из-за чего
        # заявки уходили в профильные чаты, где месяцами никто не пишет.
        steps = parse_ladder(ladder)
        order: list[tuple[list[GroupRef], str]] = []
        hi = float("inf")
        for lo in steps:
            order.append((_tier(profile, act, lo, hi), f"{pool_key}:profile:{cat_key}:a{lo:g}"))
            order.append((_tier(common, act, lo, hi), f"{pool_key}:common:a{lo:g}"))
            hi = lo
        order.append((_tier(profile, act, 0.0, hi), f"{pool_key}:profile:{cat_key}:rest"))
        order.append((_tier(common, act, 0.0, hi), f"{pool_key}:common:rest"))
    else:
        # Прежнее поведение (два порога, профильные раньше общих) — оставлено для
        # обратной совместимости вызовов без лестницы.
        prof_hot, prof_cold = _split_by_activity(profile, act, active_min_profile)
        comm_hot, comm_cold = _split_by_activity(common, act, active_min_common)
        order = [
            (prof_hot, f"{pool_key}:profile:{cat_key}:hot"),
            (prof_cold, f"{pool_key}:profile:{cat_key}"),
            (comm_hot, f"{pool_key}:common:hot"),
            (comm_cold, f"{pool_key}:common"),
        ]

    # target соблюдается СТРОГО (в оригинале Арконы тоже profile[:target]): сколько
    # групп на заявку настроено, столько и уходит — профильные, потом добор общими
    # (куда теперь входят и универсальные «Спецтехника»-чаты, см. common выше), без
    # бонуса сверху (просьба 04.08). Крю-бонус для #машинист — единственное исключение,
    # уже учтено в chosen выше.
    n_crew_bonus = len(chosen)
    for src, ckey in order:
        remaining = target + n_crew_bonus - len(chosen)
        if remaining <= 0:
            break
        _take(src, remaining, ckey)
    return chosen
