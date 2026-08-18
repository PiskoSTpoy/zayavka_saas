# -*- coding: utf-8 -*-
"""ОТМЕНА ПРЕДПРОСМОТРА И ПОВТОРНОЕ НАЖАТИЕ «РАЗОСЛАТЬ».

Две находки инвентаризации 10.08, обе бьют по доставке заявок:

1. «❌ Отмена» СЖИГАЛА ЧАТЫ НА 6 ЧАСОВ. Чаты помечаются покрытыми оптимистично
   ещё на предпросмотре (чтобы параллельная заявка другого менеджера их не
   задублировала), но при отмене пометка оставалась висеть. Человек отменял
   предпросмотр, отправлял ту же заявку заново — и она уходила в заметно меньшее
   число чатов, вплоть до нуля, без единого объяснения.

2. ВТОРОЙ ТАП по «Разослать» отвечал «Предпросмотр устарел — пришлите заявку
   заново», хотя рассылка УЖЕ ШЛА: confirm_plan возвращал None и когда план
   протух, и когда его уже забрали. Человек верил сообщению и слал дубль
   партнёрам.

Запуск: .venv/Scripts/python.exe tests/test_plan_cancel_repeat.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_plancancel.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_plancancel")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_plancancel.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus
from app.engine.manager import ENGINE

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")

TEXT = "#заявка Автокран 25 тонн, Одинцово, завтра 8:00, оплата б/н"


class W:
    def __init__(self):
        self.started = self._started = True
        self.sent = []
    async def broadcast(self, text, group_ids, delay=(0, 0)):
        self.sent += list(group_ids)
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids), "failed": []}
    async def list_groups(self): return []
    async def fetch_senders(self, *a, **kw): return []
    async def stop(self): self.started = self._started = False


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=9300, company_name="ОтменаТест")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000009301",
                                     manager_tg_id=9300)
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        cat = await repo.add_category(s, tid, "Автокран", ["автокран", "кран"])
        for i in range(6):
            await repo.add_group(s, tid, Platform.telegram, f"g{i}", f"Автокраны {i}",
                                 account_id=aid, category_id=cat.id)
        # Общие чаты (без категории) — чтобы заявки других видов техники тоже
        # находили получателей; иначе тест упирался бы в «0 чатов», а не в
        # проверяемое поведение.
        for i in range(3):
            await repo.add_group(s, tid, Platform.telegram, f"c{i}", f"Спецтехника {i}",
                                 account_id=aid)

    w = W()
    ENGINE._tg_workers[aid] = w
    ENGINE._acc_tenant[aid] = tid

    print("── 1. Отмена возвращает чаты в оборот ──")
    r1 = await ENGINE.handle_request(tid, 0, 1, TEXT,
                                     manager_tg_id=9300, confirm=True)
    first = r1.get("planned", 0)
    check(f"предпросмотр собрал чаты ({first})", first > 0)
    check("рассылки ещё не было", w.sent == [])

    from app.engine.routing import route as _route
    CLEAN = _route(TEXT, []).clean_text   # ключ покрытия — текст БЕЗ тега
    covered_before = ENGINE._covered_chats(tid, CLEAN)
    check(f"на предпросмотре чаты помечены покрытыми ({len(covered_before)}) — "
          f"так параллельная заявка коллеги их не задублирует",
          len(covered_before) == first and first > 0)

    ENGINE.discard_plan(r1["plan_id"], tenant_id=tid)
    covered_after = ENGINE._covered_chats(tid, CLEAN)
    check(f"после ОТМЕНЫ пометки сняты ({len(covered_after)} осталось) — "
          f"иначе повтор заявки 6 часов уходил бы в меньшее число чатов",
          not covered_after)

    print("\n── 2. Подтверждённая заявка чаты НЕ возвращает ──")
    # Здесь пометка обязана остаться: сообщения реально ушли, и повтор того же
    # текста не должен долбить те же чаты второй раз.
    TEXT2 = "#заявка Автокран 40 тонн, Химки, послезавтра, нал"
    r2 = await ENGINE.handle_request(tid, 0, 2, TEXT2,
                                     manager_tg_id=9300, confirm=True)
    second = r2.get("planned", 0)
    check(f"новая заявка снова собрала чаты ({second})", second > 0)
    conf = await ENGINE.confirm_plan(r2["plan_id"], tenant_id=tid)
    check("подтверждение прошло", conf and conf.get("ok"))
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    check("сообщения реально ушли", len(w.sent) == second)
    check("после ОТПРАВКИ пометки остались — повтор не задублирует чаты",
          len(ENGINE._covered_chats(tid, _route(TEXT2, []).clean_text)) == second)

    print("\n── 3. Второй тап «Разослать» не врёт про «устарело» ──")
    r4 = await ENGINE.handle_request(tid, 0, 3, "#заявка Самосвал 10 куб, песок, Москва",
                                     manager_tg_id=9300, confirm=True)
    pid = r4["plan_id"]
    c1 = await ENGINE.confirm_plan(pid, tenant_id=tid)
    check("первое нажатие запускает рассылку", c1 and c1.get("ok"))
    c2 = await ENGINE.confirm_plan(pid, tenant_id=tid)
    check("второе нажатие говорит «уже рассылается», а не «устарело»",
          c2 is not None and c2.get("already") is True)
    c3 = await ENGINE.confirm_plan("999999", tenant_id=tid)
    check("несуществующий план по-прежнему None (это честное «устарело»)",
          c3 is None)

    print("\n── 4. Разбивка проф./общ. доходит до отчёта ──")
    check("confirm_plan возвращает breakdown (раньше терялся, "
          "и человек не видел разбивку никогда)",
          isinstance(c1.get("breakdown"), dict) and c1.get("breakdown"))

    print("\n── 5. Чужой тенант планом не управляет ──")
    r5 = await ENGINE.handle_request(tid, 0, 4, "#заявка Трал на завтра, Москва",
                                     manager_tg_id=9300, confirm=True)
    check("чужой не отменит", ENGINE.discard_plan(r5["plan_id"], tenant_id=99999) is False)
    check("чужой не подтвердит",
          await ENGINE.confirm_plan(r5["plan_id"], tenant_id=99999) is None)
    check("а свой — да", ENGINE.discard_plan(r5["plan_id"], tenant_id=tid) is True)

    ENGINE._tg_workers.pop(aid, None)
    ENGINE._acc_tenant.pop(aid, None)
    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
