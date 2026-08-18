# -*- coding: utf-8 -*-
"""Предпросмотр перед рассылкой (просьба 04.08): handle_request(confirm=True)
считает группы (профильные/общие), но НЕ рассылает — план ждёт подтверждения
кнопкой. confirm_plan() запускает реальную рассылку, discard_plan() выбрасывает
план без единой отправки.

Запуск: .venv/Scripts/python.exe tests/test_plan_confirm.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_planconfirm.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_planconfirm")
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_planconfirm.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus
from app.engine.manager import ENGINE, PLAN_TTL_SEC

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class FakeWorker:
    def __init__(self):
        self.started = self._started = True
        self.calls: list[list] = []

    async def broadcast(self, text, group_ids, delay=(0, 0)):
        self.calls.append(list(group_ids))
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids), "failed": [],
                "sent_refs": [{"group_id": g, "ref": f"m{g}"} for g in group_ids]}

    async def delete_sent(self, refs):
        return {"deleted": len(refs), "failed": 0, "failed_groups": []}

    async def stop(self):
        self.started = self._started = False


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=66, company_name="ПревьюТест")
        tid = t.id
        await repo.activate_subscription(s, t.id, days=30)
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000000066",
                                     is_source=True, manager_tg_id=1)
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        cat = await repo.add_category(s, tid, "Кран", ["кран"])
        await repo.add_group(s, tid, Platform.telegram, "p1", "Кран Москва", account_id=aid, category_id=cat.id)
        await repo.add_group(s, tid, Platform.telegram, "p2", "Автокраны СВАО", account_id=aid, category_id=cat.id)
        await repo.add_group(s, tid, Platform.telegram, "c1", "Общая 1", account_id=aid)
        await repo.set_smart_routing(s, tid, True)
        await repo.set_send_target(s, tid, 0)

    w = FakeWorker()
    ENGINE._tg_workers[aid] = w; ENGINE._acc_tenant[aid] = tid

    try:
        # ============ 1) confirm=True: план посчитан, но НЕ разослан ============
        ENGINE._recent_msgs.clear()
        res = await ENGINE.handle_request(
            tid, chat_id="bot:1", message_id=401, text="#заявка кран нужен срочно",
            manager_tg_id=1, notify=None, confirm=True)
        check("план создан (awaiting_confirm)", bool(res and res.get("awaiting_confirm")))
        check("plan_id выдан", bool(res and res.get("plan_id")))
        check("breakdown посчитан (2 профильных)",
              (res or {}).get("breakdown", {}).get("Telegram", {}).get("profile") == 2)
        check("НИЧЕГО не отправлено (worker.calls пуст)", len(w.calls) == 0)
        check("dispatch_id НЕ выдан (рассылка не стартовала)", "dispatch_id" not in (res or {}))
        plan_id = res["plan_id"]
        check("план лежит в _pending_plans", plan_id in ENGINE._pending_plans)

        # ============ 2) confirm_plan: рассылка реально стартует ============
        res2 = await ENGINE.confirm_plan(plan_id, tenant_id=tid)
        check("confirm_plan вернул результат", res2 is not None)
        check("confirm_plan вернул dispatch_id", bool(res2 and res2.get("dispatch_id")))
        check("план убран из _pending_plans", plan_id not in ENGINE._pending_plans)
        # рассылка фоновая — дождаться
        task = ENGINE._active_dispatches.get(res2["dispatch_id"], (None, None))[1]
        if task:
            await task
        check("после подтверждения реально ушли все 3 группы",
              sum(len(c) for c in w.calls) == 3)

        # Повторное подтверждение того же plan_id.
        #
        # КОНТРАКТ ИЗМЕНЁН 11.08, и старое ожидание (None) было закреплением бага.
        # Раньше None возвращался И на «план протух», И на «план уже забрали» —
        # бот в обоих случаях отвечал «Предпросмотр устарел, пришлите заявку
        # заново». Человек верил и слал ДУБЛЬ партнёрам, хотя рассылка уже шла.
        # Теперь второй тап честно отвечает «уже рассылается» ({"already": True}),
        # а None остаётся только за реально протухшим/несуществующим планом —
        # это проверяется ниже отдельным блоком.
        res3 = await ENGINE.confirm_plan(plan_id, tenant_id=tid)
        check("повторное подтверждение: «уже рассылается», а не «устарело» "
              "(иначе человек шлёт дубль)",
              res3 is not None and res3.get("already") is True)
        check("повторное подтверждение НЕ запускает вторую рассылку",
              "dispatch_id" not in (res3 or {}))

        # ============ 3) discard_plan: рассылки не было вообще ============
        w.calls.clear()
        ENGINE._recent_msgs.clear()
        res4 = await ENGINE.handle_request(
            tid, chat_id="bot:1", message_id=402, text="#заявка кран ещё разок",
            manager_tg_id=1, notify=None, confirm=True)
        plan_id4 = res4["plan_id"]
        discarded = ENGINE.discard_plan(plan_id4, tenant_id=tid)
        check("discard_plan вернул True", discarded is True)
        check("план убран из _pending_plans", plan_id4 not in ENGINE._pending_plans)
        check("НИЧЕГО не ушло (отменённый предпросмотр)", len(w.calls) == 0)
        # повторный discard — план уже нет
        check("повторный discard: False", ENGINE.discard_plan(plan_id4, tenant_id=tid) is False)

        # ============ 4) чужой tenant_id не может ни подтвердить, ни отменить ============
        w.calls.clear()
        ENGINE._recent_msgs.clear()
        res5 = await ENGINE.handle_request(
            tid, chat_id="bot:1", message_id=403, text="#заявка кран третий раз",
            manager_tg_id=1, notify=None, confirm=True)
        plan_id5 = res5["plan_id"]
        wrong_tenant = tid + 999
        check("чужой tenant_id: confirm_plan отказывает",
              await ENGINE.confirm_plan(plan_id5, tenant_id=wrong_tenant) is None)
        check("план НЕ пострадал от чужой попытки — всё ещё на месте",
              plan_id5 in ENGINE._pending_plans)
        check("чужой tenant_id: discard_plan отказывает",
              ENGINE.discard_plan(plan_id5, tenant_id=wrong_tenant) is False)
        check("НИЧЕГО не ушло от чужих попыток", len(w.calls) == 0)
        # подчистим своим tenant_id
        ENGINE.discard_plan(plan_id5, tenant_id=tid)

        # ============ 5) TTL: протухший план не подтверждается ============
        w.calls.clear()
        ENGINE._recent_msgs.clear()
        res6 = await ENGINE.handle_request(
            tid, chat_id="bot:1", message_id=404, text="#заявка кран четвёртый",
            manager_tg_id=1, notify=None, confirm=True)
        plan_id6 = res6["plan_id"]
        ENGINE._pending_plans[plan_id6]["ts"] -= (PLAN_TTL_SEC + 10)   # искусственно состарили
        res7 = await ENGINE.confirm_plan(plan_id6, tenant_id=tid)
        check("протухший план: confirm_plan вернул None", res7 is None)
        check("протухший план вычищен из _pending_plans", plan_id6 not in ENGINE._pending_plans)
        check("ничего не ушло по протухшему плану", len(w.calls) == 0)

        # ============ 6) confirm=False (путь по умолчанию) — рассылка СРАЗУ, без плана ============
        w.calls.clear()
        ENGINE._recent_msgs.clear()
        before_plans = len(ENGINE._pending_plans)
        res8 = await ENGINE.handle_request(
            tid, chat_id="bot:1", message_id=405, text="#заявка кран пятый",
            manager_tg_id=1, notify=None, confirm=False)
        check("confirm=False: сразу dispatch_id, БЕЗ awaiting_confirm",
              bool(res8 and res8.get("dispatch_id")) and not res8.get("awaiting_confirm"))
        check("confirm=False: план НЕ создавался", len(ENGINE._pending_plans) == before_plans)
        task8 = ENGINE._active_dispatches.get(res8["dispatch_id"], (None, None))[1]
        if task8:
            await task8
        check("confirm=False: реально ушло сразу", sum(len(c) for c in w.calls) == 3)
    finally:
        ENGINE._tg_workers.pop(aid, None)
        ENGINE._acc_tenant.pop(aid, None)
        ENGINE._pending_plans.clear()

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
