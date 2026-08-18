# -*- coding: utf-8 -*-
"""
Одноразовый сидер: приводит конфиг тенанта «Аркона» (id=1) в соответствие с
боевым форвардером (config.json оригинала). Идемпотентен — можно гонять повторно.

Что делает:
  1. Источник (слушатель) = MAX-группа -73134611118804 «Незакрытые заявки Аркона».
     Удаляет ранее записанные (ошибочные) источники, ставит один правильный.
  2. is_source: только MAX-аккаунт слушает; WhatsApp/Telegram — только рассылка.
  3. 10 категорий Арконы (name + keywords) — как routes[] в оригинале.
  4. 7 общих MAX-групп (max_common_group_ids) — получатели любой заявки.
     (Тот же MAX-аккаунт +79055535869 — их член, проверено по логу входящих.)

НЕ трогает: WhatsApp-группы (принадлежат другим аккаунтам — импортировать отдельно),
report-chat (оставляем как есть).
"""
from __future__ import annotations

import asyncio
import sys
from sqlalchemy import select, delete

sys.path.insert(0, ".")
from app.db import get_session
from app import repo
from app.models import Platform, SourceChat, Account, AccountStatus, DestGroup

TENANT = 1
MAX_SOURCE = "-73134611118804"
MAX_SOURCE_TITLE = "Незакрытые заявки Аркона"

ARKONA_ROUTES = [
    ("Автовышка",   ["автовышк", "агп"]),
    ("Самосвал",    ["самосвал"]),
    ("Манипулятор", ["манипулятор", "кму", "маник"]),
    ("Погрузчик",   ["погрузчик", "фронтал"]),
    ("Автокран",    ["автокран", "кму", "кран"]),
    ("Экскаватор",  ["экскаватор"]),
    ("Длинномер",   ["длинномер", "длиномер", "длином", "шаланд"]),
    ("Трал",        ["трал"]),
    ("Поливомойка", ["поливомо"]),
    ("Бульдозер",   ["бульдозер", "бульдоз"]),
]

MAX_COMMON = [
    "-72112129296517", "-72206255348301", "-69485858633137",
    "-72145456973957", "-68086855917746", "-69274333724793",
    "-69345602480762",
]
# free_max_group_ids оригинала — «свободная техника». Группа та же, что в common,
# но роль иная → отдельной строкой с is_free_tech=True (в схеме нет unique).
MAX_FREE = ["-72145456973957"]


async def main():
    async with get_session() as s:
        # --- 1+2. источник и флаги is_source ---
        accs = await repo.list_accounts(s, TENANT)
        for a in accs:
            want = (a.platform == Platform.max)
            if a.is_source != want:
                a.is_source = want
        # чистим старые источники, ставим один правильный MAX
        await s.execute(delete(SourceChat).where(SourceChat.tenant_id == TENANT))
        await s.flush()
        await repo.set_source(s, TENANT, Platform.max, MAX_SOURCE, MAX_SOURCE_TITLE)

        # --- 3. категории ---
        added_cat = await repo.bulk_add_categories(s, TENANT, ARKONA_ROUTES)

        # --- 4. общие MAX-группы ---
        cur = await repo.list_groups(s, TENANT, Platform.max)
        common_ids = {g.group_id for g in cur if not g.is_free_tech}
        free_ids = {g.group_id for g in cur if g.is_free_tech}
        added_grp = 0
        for gid in MAX_COMMON:
            if gid in common_ids:
                continue
            await repo.add_group(s, TENANT, Platform.max, gid, title="MAX общая",
                                 category_id=None, is_free_tech=False)
            added_grp += 1
        for gid in MAX_FREE:
            if gid in free_ids:
                continue
            await repo.add_group(s, TENANT, Platform.max, gid, title="MAX свободная техника",
                                 category_id=None, is_free_tech=True)
            added_grp += 1

    # --- отчёт ---
    async with get_session() as s:
        srcs = await repo.list_sources(s, TENANT)
        cats = await repo.list_categories(s, TENANT)
        maxg = await repo.list_groups(s, TENANT, Platform.max)
        accs = await repo.list_accounts(s, TENANT)
    print("=== ИТОГ по тенанту Аркона (id=1) ===")
    print("Источники:")
    for x in srcs:
        print(f"  {x.platform.value}: {x.chat_id}  «{x.title}»")
    print("is_source по аккаунтам:")
    for a in accs:
        print(f"  {a.platform.value} {a.phone}: is_source={a.is_source} status={a.status.value}")
    print(f"Категории ({len(cats)}), добавлено {added_cat}:")
    for c in cats:
        print(f"  {c.name}: {c.keywords}")
    print(f"MAX-группы-получатели ({len(maxg)}), добавлено {added_grp}:")
    for g in maxg:
        print(f"  {g.group_id} free={g.is_free_tech} cat={g.category_id}")


if __name__ == "__main__":
    asyncio.run(main())
