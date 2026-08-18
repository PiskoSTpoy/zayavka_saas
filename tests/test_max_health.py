# -*- coding: utf-8 -*-
"""Устойчивый отказ MAX-аккаунта на self-heal-проходе (_start_tenant_max) —
предупредить владельца ОДИН раз.

Баг, который лечит эта проверка: MAX-аккаунт 4 просидел в бесконечном цикле
FAIL_LOGIN_TOKEN с 2026-08-01 14:39 (больше 3 суток) — pymax's reconnect=True
каждые ~20-40с честно пытался переподключиться с протухшей сессией и падал
с той же ошибкой, а heartbeat_loop каждые 5 минут дёргал _start_tenant_max
заново. Ни одного уведомления владельцу не ушло: WA-health-check это ловил
(_wa_health_check + _wa_notified), а для MAX такой проверки не было вообще —
человек узнал только когда спросил «почему бот лежит».

Проверяем: первый провал НЕ шлёт пуш (может быть транзитный обрыв сети —
WinError 121 и т.п., pymax сам переподключится), второй провал ПОДРЯД —
шлёт пуш РОВНО один раз, успешный подъём сбрасывает счётчик и «уже
предупредили», чтобы следующий отказ снова уведомил.

Запуск: .venv/Scripts/python.exe tests/test_max_health.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_maxhealth.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_maxhealth")
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_maxhealth.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus
from app.engine.manager import ENGINE
from app.engine import max_adapter

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class FakeMaxAccount:
    """Подменяет max_adapter.MaxAccount: start_existing() возвращает заранее
    заданный результат вместо реального похода в pymax/сеть."""
    _next_result = True   # управляется тестом снаружи
    _next_error = "FAIL_LOGIN_TOKEN"
    instances: list = []

    def __init__(self, account_id, phone, work_dir, on_request=None,
                 source_ids=None, on_activity=None):
        self.account_id = account_id
        self.phone = phone
        self._error = ""
        self.started = False
        FakeMaxAccount.instances.append(self)

    async def start_existing(self):
        if FakeMaxAccount._next_result:
            self.started = True
            return True
        self._error = FakeMaxAccount._next_error
        return False

    async def stop(self):
        self.started = False


async def _drain_bg():
    """_max_note_fail шлёт отчёт через self._spawn (fire-and-forget create_task) —
    дожидаемся, иначе dm_messages ещё пуст в момент проверки."""
    if ENGINE._bg_tasks:
        await asyncio.gather(*list(ENGINE._bg_tasks), return_exceptions=True)


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=888, company_name="ЗдоровьеMAX")
        tid = t.id
        await repo.activate_subscription(s, t.id, days=30)
        acc = await repo.add_account(s, tid, Platform.max, "+70000000077")
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id

    dm_messages: list[str] = []
    async def fake_sender(tg_id: int, text: str):
        dm_messages.append(text)
    ENGINE.register_dm(tid, fake_sender)

    # Этот тест — про счётчик ОТКАЗОВ подъёма аккаунта, не про импорт групп.
    # На успешном подъёме (шаг 4) движок сам фоном запускает auto_import_on_connect
    # (см. auto_import_all_platforms.py — теперь эта фоновая задача есть у ВСЕХ
    # платформ, не только у WhatsApp) — а FakeMaxAccount не умеет list_groups(),
    # и без глушения та задача добавила бы своё собственное DM поверх тех, что
    # здесь считаются, ломая assert на количество сообщений ниже.
    async def noop_import(*a, **kw):
        return None
    ENGINE.auto_import_on_connect = noop_import

    # Сессия «уже сохранена на диске» — иначе _start_tenant_max пропустит аккаунт.
    # 18.08: файла-пустышки теперь НЕДОСТАТОЧНО. Движок проверяет содержимое
    # (max_adapter.has_saved_session), потому что в бою MAX инвалидировал токены,
    # pymax вычистил записи, а файл остался — проверка «файл есть» проходила,
    # аккаунт поднимался и pymax заказывал у MAX новую SMS каждые 5 минут
    # (клиенту прилетело 286 кодов). Поэтому кладём НАСТОЯЩУЮ sqlite-сессию.
    wd = max_adapter.account_work_dir(aid)
    os.makedirs(wd, exist_ok=True)
    import sqlite3 as _sq
    _con = _sq.connect(os.path.join(wd, "session.db"))
    _con.execute("CREATE TABLE IF NOT EXISTS sessions (token TEXT, device_id TEXT)")
    _con.execute("DELETE FROM sessions")
    _con.execute("INSERT INTO sessions VALUES ('tok-test','dev-test')")
    _con.commit()
    _con.close()

    orig_cls = max_adapter.MaxAccount
    max_adapter.MaxAccount = FakeMaxAccount

    try:
        # ============ 1) первый провал: НЕ уведомляем (может быть транзитный) ======
        FakeMaxAccount._next_result = False
        n1 = await ENGINE._start_tenant_max(tid)
        check("аккаунт не поднялся (0 воркеров)", n1 == 0)
        check("счётчик провалов = 1", ENGINE._max_fail_count.get(aid) == 1)
        check("после 1-го провала пуш НЕ ушёл", len(dm_messages) == 0)
        check("аккаунт НЕ в notify_state", f"max:{aid}" not in ENGINE._notify_state)

        # ============ 2) второй провал подряд: уведомляем РОВНО один раз ===========
        n2 = await ENGINE._start_tenant_max(tid)
        await _drain_bg()
        check("аккаунт всё ещё не поднялся", n2 == 0)
        check("счётчик провалов = 2", ENGINE._max_fail_count.get(aid) == 2)
        check("после 2-го провала пуш ушёл", len(dm_messages) == 1)
        check("пуш называет MAX и номер", "MAX" in dm_messages[0] and "+70000000077" in dm_messages[0])
        check("пуш объясняет, что делать", "Подключить аккаунт" in dm_messages[0])
        check("аккаунт помечен уведомлённым", f"max:{aid}" in ENGINE._notify_state)

        # ============ 3) третий провал подряд: НЕ спамим повторно ===================
        n3 = await ENGINE._start_tenant_max(tid)
        await _drain_bg()
        check("третий провал не поднял аккаунт", n3 == 0)
        check("счётчик продолжает расти", ENGINE._max_fail_count.get(aid) == 3)
        check("повторный пуш НЕ ушёл (не спамим)", len(dm_messages) == 1)

        # ============ 4) успешное переподключение: сброс счётчика и notified =======
        FakeMaxAccount._next_result = True
        n4 = await ENGINE._start_tenant_max(tid)
        check("аккаунт поднялся (1 воркер)", n4 == 1)
        check("счётчик провалов сброшен", aid not in ENGINE._max_fail_count)
        check("отметка «уведомлён» снята", f"max:{aid}" not in ENGINE._notify_state)

        # ============ 5) новый отказ ПОСЛЕ восстановления снова уведомляет ==========
        ENGINE._max_workers.pop(aid, None)   # имитируем повторный обрыв
        FakeMaxAccount._next_result = False
        await ENGINE._start_tenant_max(tid)
        await ENGINE._start_tenant_max(tid)
        await _drain_bg()
        check("после восстановления новый устойчивый отказ уведомляет СНОВА",
              len(dm_messages) == 2)
    finally:
        max_adapter.MaxAccount = orig_cls
        ENGINE._max_workers.pop(aid, None)
        ENGINE._max_fail_count.pop(aid, None)
        ENGINE._notify_state.pop(f"max:{aid}", None)
        ENGINE._acc_tenant.pop(aid, None)
        _shutil.rmtree(wd, ignore_errors=True)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
