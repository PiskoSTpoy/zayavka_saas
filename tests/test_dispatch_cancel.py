# -*- coding: utf-8 -*-
"""Кнопка «отменить рассылку» + разбивка профильные/общие/спецтех в отчёте.

Просьба пользователя 04.08: (1) можно было остановить уже идущую рассылку
кнопкой, (2) видно, сколько групп профильных, сколько общих, сколько спецтех
(универсальных) — не как в инциденте с 379 чатами, где было непонятно, откуда
взялось число.

Запуск: .venv/Scripts/python.exe tests/test_dispatch_cancel.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_dispcancel.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_dispcancel")
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_dispcancel.db"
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


class SlowWorker:
    """broadcast() реально «висит» delay_s секунд на пачку — даёт окно для отмены,
    как настоящая рассылка с паузами анти-бана. delete_sent() — фейковое удаление
    «для всех» (просьба 04.08): фиксирует, что реально попросили удалить, и может
    имитировать частичный провал (истекло окно отзыва) по фильтру group_id."""
    def __init__(self, delay_s: float = 0.15, delete_fails_for: set | None = None):
        self.started = self._started = True
        self.delay_s = delay_s
        self.calls: list[list] = []
        self.delete_calls: list[list] = []
        self._delete_fails_for = delete_fails_for or set()
        self._msg_seq = 0

    async def broadcast(self, text, group_ids, delay=(0, 0)):
        await asyncio.sleep(self.delay_s)
        self.calls.append(list(group_ids))
        sent_refs = []
        for gid in group_ids:
            self._msg_seq += 1
            sent_refs.append({"group_id": gid, "ref": f"msg{self._msg_seq}"})
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids), "failed": [],
                "sent_refs": sent_refs}

    async def delete_sent(self, refs):
        self.delete_calls.append([r["group_id"] for r in refs])
        failed = [r["group_id"] for r in refs if r["group_id"] in self._delete_fails_for]
        deleted = len(refs) - len(failed)
        return {"deleted": deleted, "failed": len(failed), "failed_groups": failed}

    async def stop(self):
        self.started = self._started = False


async def main():
    await init_db()

    # ---------------------------------------------------------------- setup --
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=42, company_name="ОтменаТест")
        tid = t.id
        await repo.activate_subscription(s, t.id, days=30)
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000000042", is_source=True, manager_tg_id=1)
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        cat = await repo.add_category(s, tid, "Кран", ["кран"])
        # 2 профильных (категория «Кран»), 3 общих (без категории), 1 универсальная
        await repo.add_group(s, tid, Platform.telegram, "p1", "Кран Москва", account_id=aid, category_id=cat.id)
        await repo.add_group(s, tid, Platform.telegram, "p2", "Автокраны СВАО", account_id=aid, category_id=cat.id)
        await repo.add_group(s, tid, Platform.telegram, "c1", "Общая 1", account_id=aid)
        await repo.add_group(s, tid, Platform.telegram, "c2", "Общая 2", account_id=aid)
        await repo.add_group(s, tid, Platform.telegram, "c3", "Общая 3", account_id=aid)
        await repo.add_group(s, tid, Platform.telegram, "u1", "Спецтехника Москва", account_id=aid, is_universal=True)
        await repo.set_smart_routing(s, tid, True)
        await repo.set_send_target(s, tid, 0)          # без потолка — берём все 6

    try:
        # ============ 1) РАЗБИВКА profile/common/universal в отчёте ============
        w = SlowWorker(delay_s=0.0)
        ENGINE._tg_workers[aid] = w; ENGINE._acc_tenant[aid] = tid
        ENGINE._recent_msgs.clear()
        res = await ENGINE.handle_request(
            tid, chat_id=f"bot:1", message_id=301, text="#заявка кран нужен на завтра",
            manager_tg_id=1, notify=None)
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        check("заявка принята", bool(res and res.get("ok")))
        bd = (res or {}).get("breakdown", {}).get("Telegram", {})
        check("профильных 2 (категория «Кран»)", bd.get("profile") == 2)
        check("общих 3 (без категории)", bd.get("common") == 3)
        check("универсальных 1 (Спецтехника — бонус)", bd.get("universal") == 1)
        check("итого 6 = 2+3+1", (res or {}).get("counts", {}).get("Telegram") == 6)

        # ============ 2) ОТМЕНА КНОПКОЙ ПОСРЕДИ РАССЫЛКИ ============
        # batch_size=1 + медленный воркер (0.15с/пачка) → успеваем отменить после
        # 1-2 пачек из 6, остальные не должны уйти.
        async with get_session() as s:
            await repo.set_send_pacing(s, tid, batch_size=1, pause_sec=0)
        w2 = SlowWorker(delay_s=0.15)
        ENGINE._tg_workers[aid] = w2
        ENGINE._recent_msgs.clear()
        notified: list[str] = []
        async def _notify(t):
            notified.append(t)
        res2 = await ENGINE.handle_request(
            tid, chat_id="bot:1", message_id=302, text="#заявка кран нужен ещё раз",
            manager_tg_id=1, notify=_notify)
        check("рассылка №2 принята", bool(res2 and res2.get("ok")))
        dispatch_id = res2.get("dispatch_id")
        check("dispatch_id выдан", bool(dispatch_id))
        check("dispatch_id зарегистрирован как активный", dispatch_id in ENGINE._active_dispatches)

        await asyncio.sleep(0.2)   # даём уйти 1 пачке (0.15с на пачку)
        cancelled = ENGINE.cancel_dispatch(dispatch_id, tenant_id=tid)
        check("cancel_dispatch вернул True (задача была жива)", cancelled is True)
        task = ENGINE._active_dispatches.get(dispatch_id, (None, None))[1]
        if task:
            await task   # дождаться, пока _dispatch доотрабатывает отмену
        await asyncio.sleep(0.05)

        check("после отмены НЕ все 6 групп получили сообщение",
              sum(len(c) for c in w2.calls) < 6)
        check("после отмены хотя бы 1 группа успела получить (частичный прогресс)",
              sum(len(c) for c in w2.calls) >= 1)
        cancel_msgs = [m for m in notified if "отменили" in m or "отменена" in m]
        check("пришло уведомление об отмене", bool(cancel_msgs))
        if cancel_msgs:
            check("в уведомлении честно указано, сколько успело уйти (не «0 из»)",
                  "0 из" not in cancel_msgs[0])
        # === просьба 04.08: отмена ТАКЖЕ пытается удалить уже отправленное ===
        check("delete_sent реально вызван (не только зафиксировали прогресс)",
              len(w2.delete_calls) >= 1)
        check("удалили ровно те группы, что успели отправить",
              sum(len(c) for c in w2.delete_calls) == sum(len(c) for c in w2.calls))
        if cancel_msgs:
            check("в отчёте об отмене упомянуто удаление («🗑»)",
                  "🗑" in cancel_msgs[0] and "удалено" in cancel_msgs[0])
        check("dispatch_id снят с учёта после завершения", dispatch_id not in ENGINE._active_dispatches)
        check("progress снят с учёта после завершения", dispatch_id not in ENGINE._dispatch_progress)

        # повторная отмена того же (уже завершённого) dispatch_id — не проходит
        check("повторная отмена уже завершённой рассылки: False",
              ENGINE.cancel_dispatch(dispatch_id, tenant_id=tid) is False)
        # неизвестный id — не проходит
        check("отмена несуществующего dispatch_id: False",
              ENGINE.cancel_dispatch("не-существует", tenant_id=tid) is False)

        # ============ 3) ЧУЖОЙ ТЕНАНТ НЕ МОЖЕТ ОТМЕНИТЬ ============
        async with get_session() as s:
            await repo.set_send_pacing(s, tid, batch_size=1, pause_sec=0)
        w3 = SlowWorker(delay_s=0.2)
        ENGINE._tg_workers[aid] = w3
        ENGINE._recent_msgs.clear()
        res3 = await ENGINE.handle_request(
            tid, chat_id="bot:1", message_id=303, text="#заявка кран третья попытка",
            manager_tg_id=1, notify=_notify)
        dispatch_id3 = res3.get("dispatch_id")
        wrong_tenant = tid + 999
        check("чужой tenant_id: cancel_dispatch отказывает",
              ENGINE.cancel_dispatch(dispatch_id3, tenant_id=wrong_tenant) is False)
        check("после отказа задача НЕ отменена (жива)",
              dispatch_id3 in ENGINE._active_dispatches
              and not ENGINE._active_dispatches[dispatch_id3][1].done())
        # подчистим — дождёмся своей рассылки полностью (или отменим правильным tenant_id).
        # Небольшая пауза ДО отмены: даём задаче реально начать выполняться — иначе
        # это тест на другое (cancel() ДО первого тика event loop — не наш сценарий,
        # в бою кнопку жмут не раньше чем через секунды после старта рассылки).
        await asyncio.sleep(0.05)
        ENGINE.cancel_dispatch(dispatch_id3, tenant_id=tid)
        task3 = ENGINE._active_dispatches.get(dispatch_id3, (None, None))[1]
        if task3:
            await task3

        # ============ 4) ЧАСТИЧНЫЙ ПРОВАЛ УДАЛЕНИЯ — честно отражён в отчёте ============
        async with get_session() as s:
            await repo.set_send_pacing(s, tid, batch_size=1, pause_sec=0)
        # delete_fails_for = ВСЕ возможные группы этой заявки: какая бы ни ушла в
        # первой пачке до отмены (порядок профиль/общие не гарантирован жёстко),
        # её попытка удаления обязана честно провалиться — тест не завязан на
        # конкретный порядок выборки групп.
        w4 = SlowWorker(delay_s=0.15, delete_fails_for={"p1", "p2", "c1", "c2", "c3", "u1"})
        ENGINE._tg_workers[aid] = w4
        ENGINE._recent_msgs.clear()
        notified.clear()
        res4 = await ENGINE.handle_request(
            tid, chat_id="bot:1", message_id=304, text="#заявка кран четвёртая",
            manager_tg_id=1, notify=_notify)
        dispatch_id4 = res4.get("dispatch_id")
        await asyncio.sleep(0.2)   # даём уйти 1 пачке (0.15с), как в сценарии 2
        ENGINE.cancel_dispatch(dispatch_id4, tenant_id=tid)
        task4 = ENGINE._active_dispatches.get(dispatch_id4, (None, None))[1]
        if task4:
            await task4
        cancel_msgs4 = [m for m in notified if "отменили" in m]
        check("частичный провал удаления: уведомление пришло", bool(cancel_msgs4))
        if cancel_msgs4:
            check("честно указано «не удалось» (не скрыли провал)",
                  "не удалось" in cancel_msgs4[0])
    finally:
        ENGINE._tg_workers.pop(aid, None)
        ENGINE._acc_tenant.pop(aid, None)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
