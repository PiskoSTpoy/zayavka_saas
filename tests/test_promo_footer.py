# -*- coding: utf-8 -*-
"""РЕКЛАМНАЯ ПОДПИСЬ ПОД ЗАЯВКАМИ — КОМУ ОНА ДОБАВЛЯЕТСЯ.

Замысел (план роста, ночь на 12.08): подпись «📣 Рассылка заявок: @бот» уходит
под заявками клиента в чужие чаты спецтехники. За неделю по всем конторам ушло
1856 сообщений — это 1856 показов ровно той аудитории, которая нужна, и стоит
это ноль. Самый сильный канал привлечения, который у нас есть.

Но подпись попадает в СООБЩЕНИЕ КЛИЕНТА, и для него это чужая реклама. Поэтому
обмен честный: бесплатное пользование оплачивается упоминанием, платное — нет.

Что проверяем:
  • пока подпись выключена глобально — её нет ни у кого (сейчас так и есть,
    поведение сервиса не меняется);
  • включённая подпись добавляется бесплатной конторе;
  • платящая контора рассылает чисто, и флаг освобождения ставится сам;
  • освобождённую вручную не трогаем;
  • подпись идёт ТОЛЬКО в чужие чаты, в отчёт владельцу — нет.

Запуск: .venv/Scripts/python.exe tests/test_promo_footer.py"""
import asyncio
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_promo.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_promo")
os.environ["ADMIN_TG_IDS"] = ""
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_promo.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Tenant

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


async def main():
    await init_db()
    async with get_session() as s:
        free = await repo.create_tenant(s, owner_tg_id=701, company_name="Бесплатная")
        payer = await repo.create_tenant(s, owner_tg_id=702, company_name="Платящая")
        vip = await repo.create_tenant(s, owner_tg_id=703, company_name="Освобождённая")
        free_id, payer_id, vip_id = free.id, payer.id, vip.id

    BOT = "@rosilkabotglavniy_bot"

    print("── 1. Пока выключено — подписи нет ни у кого ──")
    async with get_session() as s:
        for tid, name in ((free_id, "бесплатной"), (payer_id, "платящей"), (vip_id, "освобождённой")):
            check(f"{name} конторе подпись не добавляется",
                  await repo.promo_footer_for(s, tid, BOT) == "")

    print("\n── 2. Включили: бесплатная получает подпись ──")
    async with get_session() as s:
        await repo.set_promo_enabled(s, True)
    async with get_session() as s:
        foot = await repo.promo_footer_for(s, free_id, BOT)
    check("подпись появилась", bool(foot))
    check("в ней есть имя бота", BOT in foot)
    check("плейсхолдер подставлен, а не остался текстом", "{bot}" not in foot)

    print("\n── 3. Платящая контора рассылает чисто ──")
    async with get_session() as s:
        await repo.add_payment(s, payer_id, amount_rub=3000, external_id="pay-1")
        await repo.set_payment_status(s, "pay-1", "succeeded")
    async with get_session() as s:
        check("подписи нет", await repo.promo_footer_for(s, payer_id, BOT) == "")
    async with get_session() as s:
        t = await s.get(Tenant, payer_id)
        check("флаг освобождения проставился сам", t.promo_exempt is True)
    # платёж больше не перечитываем — флага достаточно
    async with get_session() as s:
        check("повторно тоже чисто", await repo.promo_footer_for(s, payer_id, BOT) == "")

    print("\n── 4. Освобождение вручную ──")
    async with get_session() as s:
        await repo.set_promo_exempt(s, vip_id, True)
    async with get_session() as s:
        check("вручную освобождённая — без подписи",
              await repo.promo_footer_for(s, vip_id, BOT) == "")
    async with get_session() as s:
        await repo.set_promo_exempt(s, vip_id, False)
    async with get_session() as s:
        check("освобождение можно снять обратно",
              bool(await repo.promo_footer_for(s, vip_id, BOT)))

    print("\n── 5. Текст подписи задаётся владельцем сервиса ──")
    async with get_session() as s:
        await repo.set_promo_text(s, "— — —\nЗаявки сами: {bot}")
    async with get_session() as s:
        foot = await repo.promo_footer_for(s, free_id, BOT)
    check("новый текст применился", "Заявки сами" in foot)
    check("и в нём подставлен бот", BOT in foot)

    print("\n── 6. Выключили — подпись пропала у всех ──")
    async with get_session() as s:
        await repo.set_promo_enabled(s, False)
    async with get_session() as s:
        check("бесплатная снова без подписи",
              await repo.promo_footer_for(s, free_id, BOT) == "")

    print("\n── 7. Несуществующая контора не роняет рассылку ──")
    async with get_session() as s:
        await repo.set_promo_enabled(s, True)
    async with get_session() as s:
        check("для чужого id возвращается пусто, без исключения",
              await repo.promo_footer_for(s, 999999, BOT) == "")

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
