# -*- coding: utf-8 -*-
"""Регрессии на находки третьего аудита (29.07): отчёт о доставке, повторная
рассылка при правке, пульс, дедуп после сбоя, честный расчёт активности.
Запуск: .venv/Scripts/python.exe tests/test_round3_fixes.py"""
import asyncio, os, sys, pathlib, tempfile, time
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")

STATE = tempfile.mkdtemp(prefix="fwd_round3_")
os.environ["FORWARDER_STATE_DIR"] = STATE
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_round3.db'}"
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")

_dbf = ROOT / "data" / "test_round3.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session
from app import repo
from app.models import Platform, AccountStatus
from app.engine.manager import ENGINE, write_heartbeat, _HEARTBEAT_FILE, _SENT_MSGS_FILE

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class _FakeWorker:
    """Заглушка адаптера: поведение задаётся сценарием. started=True — иначе
    _tenant_workers_all считает воркер лежащим и рассылка молча пропускается."""
    def __init__(self, scenario):
        self.scenario = scenario
        self.calls = []
        self.started = True

    async def broadcast(self, text, gids, delay=(0, 0)):
        self.calls.append(list(gids))
        return dict(self.scenario, total=len(gids))



async def wait_report(reports, marker="Доставлено", timeout=8.0):
    """Дождаться отчёта о рассылке, а не спать вслепую.

    Рассылка идёт ФОНОВОЙ задачей, а тест сразу после проверки подменяет
    сценарий воркера на успешный. Фиксированный sleep(0.3) означал гонку: стоит
    пути рассылки стать чуть длиннее (пара лишних запросов к БД), и заявка
    уходила уже с НОВЫМ сценарием — проверки «0 из 10» и «оборвал» падали, хотя
    код работал правильно. Ждём по факту появления отчёта.
    """
    import asyncio as _a
    end = _a.get_event_loop().time() + timeout
    while _a.get_event_loop().time() < end:
        hit = next((r for r in reports if marker in r), None)
        if hit:
            return hit
        await _a.sleep(0.05)
    return ""


async def main():
    await init_db()

    # ---------- 1. Отчёт о доставке при отказе аккаунта ----------
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=71, company_name="ОтчётТест")
        await repo.activate_subscription(s, t.id, days=30)
        acc = await repo.add_account(s, t.id, Platform.telegram, "+79999999999", is_source=True)
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        for i in range(10):
            await repo.add_group(s, t.id, Platform.telegram, f"-100{i:04}",
                                 f"группа {i}", account_id=acc.id)
        await repo.set_source(s, t.id, Platform.telegram, "-77777777", "Тестовый источник")
        tid = t.id

    # Внедряем фейковый воркер
    fake = _FakeWorker({"ok": 0, "error": 10, "failed": [],
                         "account_error": "FloodWait: 3600 сек"})
    ENGINE._tg_workers = {acc.id: fake}
    ENGINE._acc_tenant[acc.id] = tid

    plain_reports = []
    async def _capture_plain(tenant_id, text):
        plain_reports.append(text)
    ENGINE._send_plain_report = _capture_plain
    async def _capture_report(*a, **k): pass
    ENGINE._send_report = _capture_report

    # Без типа → все группы попадают в общий пул рассылки.
    await ENGINE.handle_request(tid, -77777777, 111, "#заявка Тестовый текст на 10 групп")
    delivered_report = await wait_report(plain_reports)
    check("отчёт больше НЕ говорит «Доставлено 10 из 10» при отказе аккаунта",
          "10 из 10" not in delivered_report)
    check("отчёт называет число реально доставленных (0)", "0 из 10" in delivered_report)
    check("отчёт объясняет, что канал стоит и можно перезакинуть",
          "оборвал" in delivered_report and "перешлите заявку заново" in delivered_report.lower()
          or "пришлите заявку заново" in delivered_report.lower())

    # мёртвая группа получила бы 5-й неуспех и отключилась — но при отказе аккаунта
    # мы НЕ засчитываем ей ни успех, ни провал (не за что винить чат)
    async with get_session() as s:
        gs = await repo.list_groups(s, tid, Platform.telegram)
    check("fail_streak групп не изменён при отказе аккаунта",
          all(g.fail_streak == 0 for g in gs))

    # ---------- 2. Дедуп снимается при сбое → повтор проходит ----------
    plain_reports.clear()
    fake.scenario = {"ok": 10, "error": 0, "failed": []}   # теперь дошло
    # Без типа → все группы попадают в общий пул рассылки.
    await ENGINE.handle_request(tid, -77777777, 111, "#заявка Тестовый текст на 10 групп")
    delivered2 = await wait_report(plain_reports)
    check("повтор ТОЙ ЖЕ заявки после сбоя проходит (дедуп снят)",
          "10 из 10" in delivered2)

    # ---------- 3. Правка сообщения-заявки НЕ рассылает второй раз ----------
    plain_reports.clear()
    fake.calls.clear()
    # заявка ушла
    fake.scenario = {"ok": 10, "error": 0, "failed": []}
    await ENGINE.handle_request(tid, -77777777, 222, "#заявка Автокран 25т")
    await asyncio.sleep(0.3)
    check("заявка успешно ушла", len(fake.calls) == 1)
    # диспетчер правит то же сообщение через час — дедуп по 5-мин окну уже не ловит.
    # ВАЖНО: правка БЕЗ слова-закрытия (изменил тоннаж) — иначе новая логика сочла бы
    # заявку закрытой и уведомление о правке не пришло бы (см. отдельную проверку ниже).
    ENGINE._recent_msgs.clear()  # эмулируем «прошло больше 5 минут»
    await ENGINE.handle_request(tid, -77777777, 222,
                                "#заявка Автокран 30т изменил тоннаж", is_edit=True)
    await asyncio.sleep(0.2)
    check("правка уже разосланной заявки не отправляется повторно", len(fake.calls) == 1)
    edit_report = next((r for r in plain_reports if "правил" in r.lower()), "")
    check("клиенту приходит уведомление о правке (ушла прежняя версия)",
          bool(edit_report))
    # правка со словом «ЗАКРЫТО» — заявка помечается закрытой, повторно не шлём и
    # уведомление о правке НЕ отправляем (это закрытие, а не изменение заявки).
    fake.calls.clear()
    await ENGINE.handle_request(tid, -77777777, 222,
                                "#заявка Автокран 30т ЗАКРЫТО", is_edit=True)
    await asyncio.sleep(0.1)
    check("правка «ЗАКРЫТО» не рассылается повторно", len(fake.calls) == 0)

    # правка сообщения, где ТЕГ дописали (заявка ещё не рассылалась) — должна уйти
    fake.calls.clear()
    await ENGINE.handle_request(tid, -77777777, 333,
                                "#заявка Манипулятор", is_edit=True)
    await asyncio.sleep(0.3)
    check("правка НОВОГО сообщения (дописан тег) продолжает работать",
          len(fake.calls) == 1)

    # реестр разосланных на диске
    check("реестр разосланных сообщений персистится", os.path.exists(_SENT_MSGS_FILE))

    # ---------- 4. Пульс — есть сразу после старта, не через 30 секунд ----------
    try: os.remove(_HEARTBEAT_FILE)
    except FileNotFoundError: pass
    write_heartbeat()
    check("write_heartbeat пишет метку немедленно", os.path.exists(_HEARTBEAT_FILE))
    age = time.time() - int(open(_HEARTBEAT_FILE).read().strip())
    check("метка свежая (< 5с)", age < 5)

    # ---------- 5. Активность за неполный день не занижается вдвое ----------
    async with get_session() as s:
        # только сегодня, 100 сообщений
        await repo.bump_activity(s, tid, Platform.max, {"today_only": 100})
    async with get_session() as s:
        m = await repo.activity_map(s, tid, Platform.max)
    now = __import__("datetime").datetime.now()
    frac = (now - __import__("datetime").datetime.combine(now.date(),
                                                          __import__("datetime").time.min)
            ).total_seconds() / 86400
    expected = 100 / max(0.25, min(1.0, frac))
    check("тем в сутки посчитан по прошедшей ДОЛЕ дня, а не по целым суткам",
          abs(m.get("today_only", 0) - expected) < 1)

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
