# -*- coding: utf-8 -*-
"""ДЕМО (только чтение, без записи в БД): берёт живой список Telegram-групп аккаунта
тенанта и показывает, как авто-классификатор по названию делит их на рабочие
(спецтех) и личные. Запуск при ОСТАНОВЛЕННОМ движке (сессия занята одним клиентом)."""
import asyncio, sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from app.db import get_session
from app import repo
from app.models import Platform
from app.engine.telegram_adapter import TelegramWorker
from app.engine import group_filter

TENANT = 1

async def main():
    async with get_session() as s:
        accs = await repo.list_accounts(s, TENANT, Platform.telegram)
        acc = next((a for a in accs if a.status.value == "active"), accs[0] if accs else None)
        if not acc:
            print("нет TG-аккаунта"); return
        session = await repo.get_account_session(s, acc.id)
        cats = await repo.list_categories(s, TENANT)
    # account_id и device_fp обязательны: скрипт подключается БОЕВОЙ сессией
    # клиента, и без них Telegram увидел бы вход того же аккаунта с другого
    # «устройства», чем обычный воркер.
    w = TelegramWorker(session, proxy=acc.proxy, account_id=acc.id,
                       device_fp=getattr(acc, "device_fp", "") or "")
    await w.start([], None)
    groups = await w.list_groups()
    await w.stop()

    res = group_filter.classify_groups(groups, cats)
    spec, common, dropped = res["spec"], res["common"], res["dropped"]
    catname = {c.id: c.name for c in cats}
    print(f"Всего Telegram-групп у аккаунта: {len(groups)}")
    print(f"  → РАБОЧИХ (спецтех): {len(spec)+len(common)}  (по категориям {len(spec)}, общих {len(common)})")
    print(f"  → ЛИЧНЫХ/мусор отсеяно: {len(dropped)}")
    print("\nПримеры РАБОЧИХ с категорией:")
    for gid, title, cid in spec[:12]:
        print(f"   [{catname.get(cid,'?'):12}] {title[:45]}")
    print("\nПримеры РАБОЧИХ общих:")
    for gid, title in common[:10]:
        print(f"   [общая]        {title[:45]}")
    print("\nПримеры ОТСЕЯННЫХ (личное/мусор — в рассылку НЕ пойдут):")
    for gid, title in dropped[:15]:
        print(f"   [drop]  {title[:50]}")

if __name__ == "__main__":
    asyncio.run(main())
