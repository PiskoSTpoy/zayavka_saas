# -*- coding: utf-8 -*-
"""Оплата подписки (ЮKassa): учёт платежа, единоразовое зачисление, продление,
дослеживание после рестарта. Сеть НЕ трогаем — ЮKassa подменена заглушкой.
Запуск: .venv/Scripts/python.exe tests/test_payments.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_pay.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_payments")
# Изоляция прогона: остатки дедупа/курсоров от прошлого запуска заставляли
# считать свежие заявки дублями — тест падал «через раз» и маскировал регрессии.
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_pay.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=555001, company_name="Плательщик")
        tid = t.id
        paid_before = await repo.subscription_active(s, tid)
    check("до оплаты подписка НЕ активна", paid_before is False)

    # ── платёж создан и записан ──
    async with get_session() as s:
        p = await repo.add_payment(s, tid, 4990, external_id="pay_test_1")
    async with get_session() as s:
        found = await repo.get_payment_by_external(s, "pay_test_1")
        pend = await repo.pending_payments(s)
    check("платёж сохранён", found is not None and found.amount_rub == 4990)
    check("платёж в очереди на дослеживание", any(x.external_id == "pay_test_1" for x in pend))

    # ── оплата прошла: зачисляем РОВНО один раз ──
    async with get_session() as s:
        first = await repo.set_payment_status(s, "pay_test_1", "succeeded")
    async with get_session() as s:
        second = await repo.set_payment_status(s, "pay_test_1", "succeeded")
    check("первое зачисление засчитано", first is True)
    check("повторный опрос НЕ зачисляет второй раз", second is False)

    async with get_session() as s:
        await repo.activate_subscription(s, tid, days=30)
        active = await repo.subscription_active(s, tid)
        pend2 = await repo.pending_payments(s)
    check("после оплаты подписка активна", active is True)
    check("оплаченный платёж ушёл из очереди", not any(x.external_id == "pay_test_1" for x in pend2))

    # ── продление: срок прибавляется к остатку, а не обнуляет его ──
    async with get_session() as s:
        sub1 = await repo.get_tenant(s, tid)
        from sqlalchemy import select
        from app.models import Subscription
        s1 = (await s.execute(select(Subscription).where(Subscription.tenant_id == tid))).scalar_one()
        until1 = s1.paid_until
    async with get_session() as s:
        await repo.activate_subscription(s, tid, days=30)
        s2 = (await s.execute(select(Subscription).where(Subscription.tenant_id == tid))).scalar_one()
        until2 = s2.paid_until
    check("продление прибавляет дни к остатку", (until2 - until1).days >= 29)

    # ── отменённый платёж подписку не включает ──
    async with get_session() as s:
        t2 = await repo.create_tenant(s, owner_tg_id=555002, company_name="Отменивший")
        tid2 = t2.id
        await repo.add_payment(s, tid2, 4990, external_id="pay_test_2")
    async with get_session() as s:
        res = await repo.set_payment_status(s, "pay_test_2", "canceled")
        active2 = await repo.subscription_active(s, tid2)
    check("отмена не считается оплатой", res is False)
    check("после отмены подписка НЕ активна", active2 is False)

    # ── модуль оплаты: без ключей ничего не создаётся ──
    from app import payments
    from app import config as cfg
    old_id, old_key = cfg.YOOKASSA_SHOP_ID, cfg.YOOKASSA_SECRET_KEY
    cfg.YOOKASSA_SHOP_ID, cfg.YOOKASSA_SECRET_KEY = "", ""
    check("без ключей ЮKassa считается ненастроенной", payments.is_configured() is False)
    r = await payments.create_payment(100, "тест", "https://t.me/x")
    check("без ключей платёж не создаётся (внятная ошибка)", "error" in r)

    # ── с ключами: создание и статус (ЮKassa подменена) ──
    cfg.YOOKASSA_SHOP_ID, cfg.YOOKASSA_SECRET_KEY = "123", "test_key"
    check("с ключами модуль считается настроенным", payments.is_configured() is True)
    payments._create_sync = lambda a, d, u, m: {"id": "pay_fake", "status": "pending",
                                                "url": "https://yookassa/pay"}
    r = await payments.create_payment(4990, "подписка", "https://t.me/bot", {"tenant_id": "1"})
    check("платёж создан, ссылка получена", r.get("id") == "pay_fake" and r.get("url"))

    seq = ["pending", "pending", "succeeded"]
    payments._status_sync = lambda pid: seq.pop(0) if seq else "succeeded"
    st = await payments.wait_for_payment("pay_fake", timeout=5, interval=0.01)
    check("ожидание доводит до финального статуса", st == "succeeded")

    payments._status_sync = lambda pid: "canceled"
    st2 = await payments.wait_for_payment("pay_fake", timeout=5, interval=0.01)
    check("отмена распознаётся как финальный статус", st2 == "canceled")

    payments._status_sync = lambda pid: "pending"
    st3 = await payments.wait_for_payment("pay_fake", timeout=0.05, interval=0.01)
    check("неоплаченный за отведённое время → expired", st3 == "expired")

    cfg.YOOKASSA_SHOP_ID, cfg.YOOKASSA_SECRET_KEY = old_id, old_key
    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
