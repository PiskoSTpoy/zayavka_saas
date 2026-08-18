# -*- coding: utf-8 -*-
"""Пере-категоризация WA2 и WA3: в пулы попадают ТОЛЬКО спецтехнические/заявочные
группы (белый список отраслевых слов), НЕ-спец (корпоративы, внутренние Аркона/Спецкар
каналы, личное, номера машин) выбрасываются. Профиль — по ключевым словам маршрута,
остальное спец → общие. Пишет config.json и config.full_backup.json."""
import json
import re
import os

BASE = os.path.dirname(os.path.abspath(__file__))

# Жёсткий чёрный список: НИКОГДА не рассылать (внутренние/корпоратив/личное/мусор).
HARD = ['undefined', 'аркона', 'спецкар', 'arkona', 'корпорат', 'новый год', '8 март',
        'офис', 'договор', 'претензи', 'обучени', 'найм', 'ассистент', 'семейн', 'тайный',
        'санта', 'инстаграм', 'мособлгаз', 'ховрино', 'на троих', 'чат ссылок',
        'ссылки на групп', 'куплю', 'запчаст', 'ремонт техник', 'чёрный спис', 'черный спис',
        'чёрный список', 'черный список', 'чс ', 'блокировк', 'кидал', 'реклама', 'клиенты',
        'подрядчик', '1с', 'доработк', 'косяк', 'визир', 'азовзернотранс', 'документ',
        'грунт365', 'grunt365', 'шакман', 'ситрак', 'камаз', 'точки утилизац']

# Белый список спецтехники / заявок (группа — цель рассылки, если совпало).
SPEC = ['заяв', 'заказ', 'аренд', 'спецтех', 'услуг', 'техник', 'погруз', 'погр', 'экскав',
        'эксков', 'экск', 'экс.', 'вышк', 'агп', 'манипул', 'кму', 'кран', 'самосвал', 'самосв',
        'трал', 'бульдозер', 'шаланд', 'длином', 'вездеход', 'грейдер', 'каток', 'катк',
        'асфальт', 'фреза', 'ямобур', 'гнб', 'свае', 'миксер', 'бетон', 'насос', 'jcb', 'бобк',
        'эп', 'э.п', 'пп', 'фп', 'компр', 'жби', 'бара', 'укладчик', 'тонар', 'лесовоз', 'илосос',
        'вилочн', 'вил.', 'телескоп', 'тел.', 'ковш', 'бытовк', 'скол', 'дорожн', 'подъ',
        'коммунальн', 'полив', 'кирп', 'вторичк', 'асф', 'машинист', 'оператор', 'водител',
        'миник', 'мини', 'груз', 'загруз', 'неруд', 'нер ', 'нер+', 'песок', 'щеб', 'гравий',
        'грунт', 'чернозём', 'чернозем', 'торф', 'доставк', 'перевоз', 'перевал', 'вывоз',
        'снег', 'контейнер', 'пухто', 'мусор', 'мус.', 'свал', 'эвакуат', 'трактор', 'карьер',
        'стройматериал', 'строит', 'розыск', 'тон', 'отвал', 'металловоз', 'уборочн', 'исполнит',
        'сыпуч', 'met.', 'мет.', 'кол.', 'гус.', 'ав.', 'фр.', 'надёжн', 'надежн', 'собственник']

cfg = json.load(open(os.path.join(BASE, "config.json"), encoding="utf-8"))
routes = cfg["routes"]
kw = [(r["name"], [k.lower() for k in r.get("keywords", [])]) for r in routes]


def classify(name):
    """-> 'drop' | список совпавших маршрутов (профиль) | 'common'."""
    low = name.lower()
    if any(x in low for x in HARD):
        return "drop"
    hits = [rn for rn, ks in kw if any(k in low for k in ks)]
    if hits:
        return hits
    if any(s in low for s in SPEC):
        return "common"
    return "drop"


def run(acct, logf, gkey, ckey):
    seen = set()
    groups = []
    for ln in open(os.path.join(BASE, logf), encoding="utf-8", errors="replace"):
        m = re.match(r"(\S+@g\.us)\s*\|\s*(.+)", ln.strip())
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            groups.append((m.group(1), m.group(2).strip()))
    prof = {r["name"]: [] for r in routes}
    common = []
    dropped = 0
    for gid, name in groups:
        c = classify(name)
        if c == "drop":
            dropped += 1
        elif c == "common":
            common.append(gid)
        else:
            for rn in c:
                prof[rn].append(gid)
    for tgt in (cfg, json.load(open(os.path.join(BASE, "config.full_backup.json"), encoding="utf-8"))):
        pass
    return prof, common, dropped, len(groups)


def apply_to(cfg_obj, prof, common, gkey, ckey):
    cfgr = {r["name"]: r for r in cfg_obj["routes"]}
    for name, gids in prof.items():
        if name in cfgr:
            cfgr[name][gkey] = gids
    cfg_obj[ckey] = common


# WA2 и WA3
res = {}
for acct, logf, gkey, ckey in (("WA2", "wa2_link.log", "wa2_group_ids", "wa2_common_group_ids"),
                                ("WA3", "wa3_link.log", "wa3_group_ids", "wa3_common_group_ids")):
    prof, common, dropped, total = run(acct, logf, gkey, ckey)
    res[acct] = (prof, common, dropped, total, gkey, ckey)

master = json.load(open(os.path.join(BASE, "config.full_backup.json"), encoding="utf-8"))
for acct, (prof, common, dropped, total, gkey, ckey) in res.items():
    apply_to(cfg, prof, common, gkey, ckey)
    apply_to(master, prof, common, gkey, ckey)
    spec = sum(len(v) for v in prof.values()) + len(common)
    print(f"{acct}: всего {total} -> спец {spec} (профиль {spec-len(common)} + общие {len(common)}), выкинуто не-спец/undefined {dropped}")

json.dump(cfg, open(os.path.join(BASE, "config.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=2)
json.dump(master, open(os.path.join(BASE, "config.full_backup.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("записано в config.json + config.full_backup.json")
