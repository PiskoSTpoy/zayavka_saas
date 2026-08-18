# -*- coding: utf-8 -*-
"""Регрессии по находкам аудита (28.07.2026). Каждый тест закрывает конкретный баг.
Запуск: .venv/Scripts/python.exe tests/test_audit_fixes.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_auditfix.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_audit_fixes")
# Изоляция прогона: остатки дедупа/курсоров от прошлого запуска заставляли
# считать свежие заявки дублями — тест падал «через раз» и маскировал регрессии.
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_auditfix.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus
from app.engine.routing import GroupRef, select_groups

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


async def main():
    await init_db()

    # ── CRITICAL: повторный ввод номера НЕ должен стирать рабочую сессию ──
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=900, company_name="Аудит")
        tid = t.id
        acc = await repo.add_account(s, tid, Platform.telegram, "+79990000001", is_source=True)
        await repo.set_account_secret(s, acc.id, session="ЖИВАЯ-СЕССИЯ")
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
    async with get_session() as s:
        again = await repo.add_account(s, tid, Platform.telegram, "+79990000001")  # переподключение
    async with get_session() as s:
        sess = await repo.get_account_session(s, aid)
        accs = await repo.list_accounts(s, tid, Platform.telegram)
    check("повторное подключение: тот же аккаунт (без дубля)", again.id == aid and len(accs) == 1)
    check("КРИТИЧНО: рабочая сессия НЕ стёрта", sess == "ЖИВАЯ-СЕССИЯ")
    check("КРИТИЧНО: статус остался active", accs[0].status == AccountStatus.active)

    # ── HIGH: add_group — get-or-create, без дублей получателей ──
    async with get_session() as s:
        g1 = await repo.add_group(s, tid, Platform.telegram, "-1001", "Самосвалы", account_id=aid)
        g2 = await repo.add_group(s, tid, Platform.telegram, "-1001", "Самосвалы", account_id=aid)
    async with get_session() as s:
        gs = await repo.list_groups(s, tid, Platform.telegram)
    check("повторный импорт не плодит дубль группы", g1.id == g2.id and len(gs) == 1)

    # ── HIGH: мягкое удаление — импорт не вернёт убранный чат ──
    async with get_session() as s:
        await repo.remove_group(s, g1.id, tenant_id=tid)
    async with get_session() as s:
        known = await repo.group_ids_set(s, tid, Platform.telegram)
        gs = await repo.list_groups(s, tid, Platform.telegram)
    check("убранная группа остаётся известной импорту", "-1001" in known)
    check("убранная группа выключена", gs[0].disabled is True)

    # ── HIGH: здоровье получателей считается ПО АККАУНТУ ──
    async with get_session() as s:
        accB = await repo.add_account(s, tid, Platform.telegram, "+79990000002")
        await repo.set_account_status(s, accB.id, AccountStatus.active)
        bid = accB.id
        await repo.add_group(s, tid, Platform.telegram, "-2002", "Общая", account_id=aid)
        await repo.add_group(s, tid, Platform.telegram, "-2002", "Общая", account_id=bid)
    for _ in range(repo.FAIL_STREAK_LIMIT):
        async with get_session() as s:
            await repo.mark_send_results(s, tid, Platform.telegram, {"-2002"}, set(), account_id=aid)
    async with get_session() as s:
        rows = [g for g in await repo.list_groups(s, tid, Platform.telegram) if g.group_id == "-2002"]
    a_row = next(g for g in rows if g.account_id == aid)
    b_row = next(g for g in rows if g.account_id == bid)
    check("группа отключена у сбоящего аккаунта", a_row.disabled is True)
    check("у второго аккаунта та же группа ОСТАЛАСЬ рабочей", b_row.disabled is False)

    # ── HIGH: курсор ротации отдельный на категорию ──
    big = [GroupRef(id=100+i, platform="max", group_id=f"S{i}", category_id=1) for i in range(20)]
    small = [GroupRef(id=200+i, platform="max", group_id=f"K{i}", category_id=2) for i in range(3)]
    cur = {}
    seen = set()
    for _ in range(4):                                   # чередуем крупную и мелкую категории
        for g in select_groups(big + small, "max", {1}, target=5, cursors=cur, pool_key="t"):
            seen.add(g.group_id)
        select_groups(big + small, "max", {2}, target=5, cursors=cur, pool_key="t")
    check("мелкая категория не сбрасывает охват крупной (20/20 групп)",
          len({g for g in seen if g.startswith("S")}) == 20)

    # ── MEDIUM: два тенанта на владельца не ломают /start ──
    async with get_session() as s:
        await repo.create_tenant(s, owner_tg_id=900, company_name="Дубль")
    async with get_session() as s:
        t2 = await repo.get_tenant_by_owner(s, 900)
    check("гонка регистрации не роняет get_tenant_by_owner", t2 is not None)

    # ── ПОДПИСКА: без активной оплаты рассылки нет, с оплатой — есть ──
    from app.engine.manager import ENGINE

    class FakeWorker:
        def __init__(self):
            self.started = self._started = True
            self.sent = []
        async def broadcast(self, text, group_ids, delay=(0, 0)):
            self.sent.append(list(group_ids))
            return {"ok": len(group_ids), "error": 0, "total": len(group_ids), "failed": []}
        async def stop(self):
            self.started = self._started = False

    async with get_session() as s:
        t3 = await repo.create_tenant(s, owner_tg_id=901, company_name="Неоплаченная")
        tid3 = t3.id
        a3 = await repo.add_account(s, tid3, Platform.telegram, "+79990000003", is_source=True)
        await repo.set_account_status(s, a3.id, AccountStatus.active)
        a3id = a3.id
        await repo.add_group(s, tid3, Platform.telegram, "-3003", "Самосвалы", account_id=a3id)
    fw3 = FakeWorker()
    ENGINE._tg_workers[a3id] = fw3
    ENGINE._acc_tenant[a3id] = tid3

    ENGINE._last_dispatch = None
    await ENGINE.handle_request(tid3, chat_id=-1, message_id=5001,
                                text="#заявка нужен самосвал 89261110001")
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    check("без активной подписки рассылки НЕТ", not any(b == ["-3003"] for b in fw3.sent))

    async with get_session() as s:
        await repo.activate_subscription(s, tid3, days=30)
    ENGINE._last_dispatch = None
    await ENGINE.handle_request(tid3, chat_id=-1, message_id=5002,
                                text="#заявка нужен самосвал другой текст 89261110002")
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    check("после оплаты рассылка пошла", any(b == ["-3003"] for b in fw3.sent))

    # ── Отчёты БЕЗ HTML: MAX/WhatsApp разметку не парсят, клиент видел «<b>» ──
    import inspect
    from app.engine import manager as M
    src = inspect.getsource(M)
    body = src[src.index("async def _send_report"):]
    body = body[:body.index("def _tenant_worker")]
    # комментарии не считаем — в них «<b>» упомянут как объяснение фикса
    code_only = "\n".join(l.split("#")[0] for l in body.splitlines())
    check("в отчёте о рассылке нет HTML-тегов", "<b>" not in code_only)

    # ── Свои сообщения не накручивают рейтинг активности ──
    from app.engine import telegram_adapter as TA, max_adapter as MA
    check("Telegram: своё сообщение не считается активностью",
          'getattr(ev, "out", False)' in inspect.getsource(TA))
    check("MAX: своё сообщение не считается активностью",
          "_is_own(sender)" in inspect.getsource(MA))

    # ── Замок на аккаунт: параллельные заявки не шлют одновременно ──
    check("рассылка берёт замок на аккаунт", "_acc_locks" in src and "lock.acquire()" in src)

    # ── Отметка дневного отчёта на диске (после рестарта не дублируется) ──
    check("дневная сводка помечается на диске", "daily_report.txt" in src)

    # ── Пролог рассылки не роняет заявку при сбое БД/отчёта ──
    disp = src[src.index("async def _dispatch"):]
    disp = disp[:disp.index("async def _run")]
    check("сбой настроек/отчёта не отменяет рассылку",
          disp.count("try:") >= 2 and "рассылку продолжаю" in disp)

    # ── Навигация сбрасывает незаконченный диалог (иначе случайное число
    #    молча становилось чатом-источником) ──
    from app.tenant import client_bot as CB

    class _FakeState:
        def __init__(self, st): self.st = st; self.cleared = False
        async def get_state(self): return self.st
        async def clear(self): self.cleared = True; self.st = None

    class _FakeCb:
        def __init__(self, d): self.data = d

    async def _noop_handler(event, data): return "ok"

    st1 = _FakeState("SourceFSM:chat_id")
    await CB._drop_stale_fsm(_noop_handler, _FakeCb("groups"), {"state": st1})
    check("уход в меню сбрасывает ввод источника", st1.cleared is True)

    st2 = _FakeState("SourceFSM:chat_id")
    await CB._drop_stale_fsm(_noop_handler, _FakeCb("srcplat:max"), {"state": st2})
    check("продолжение диалога (srcplat) состояние НЕ сбрасывает", st2.cleared is False)

    st3 = _FakeState(None)
    r = await CB._drop_stale_fsm(_noop_handler, _FakeCb("menu"), {"state": st3})
    check("без активного диалога хендлер вызывается как обычно", r == "ok")

    # ── Чужой в клиентском кабинете получает ВНЯТНЫЙ ответ, а не тишину ──
    from app.tenant import runner as RN
    src_rn = inspect.getsource(RN)
    # Формулировка обновлена вместе с фичей «команда»: теперь доступ есть у владельца
    # И приглашённых сотрудников, посторонний по-прежнему получает внятный ответ.
    # Текст обновлён вместе с фичей «вход только по ссылке-приглашению» (кабинет стал
    # закрытым): проверяем СМЫСЛ — постороннему объясняют отказ и как получить доступ.
    check("посторонний получает объяснение, а не молчание",
          "закрытый кабинет" in src_rn and "ссылке-приглашению" in src_rn)
    check("посторонний направляется к главному боту", "MAIN_BOT_USERNAME" in src_rn)
    check("ответ постороннему не спамит (кулдаун)", "3600" in src_rn)
    check("главный бот принимает ЛЮБОГО (нет фильтра владельца)",
          "outer_middleware" not in inspect.getsource(__import__(
              "app.registrar.bot", fromlist=["x"])))

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
