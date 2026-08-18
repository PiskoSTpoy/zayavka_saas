# -*- coding: utf-8 -*-
"""ВЕЧЕРНЯЯ ЛИДОГЕНЕРАЦИЯ НЕ ДОЛЖНА ПАДАТЬ МОЛЧА.

Разбор 09.08. Планировщик вызывал `self._spawn(self.max_run_lead_pipeline(tid))`
и ВЫБРАСЫВАЛ результат. А пайплайн возвращает причину отказа словами:

    у этого кабинета подключено несколько MAX-номеров (...) — непонятно,
    с какого слать. Выберите командой /leads_account

Именно это и происходило у тенанта 1 каждый вечер с 06.08: два MAX-номера,
явный выбор не сделан → отказ → в никуда. 179 лидов ждали в очереди, владелец
был уверен, что рассылка идёт. Молча падающая фоновая задача = неработающая.

Проверяем: и отказ, и успех доходят до владельца.

Запуск: .venv/Scripts/python.exe tests/test_lead_report.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_leadrep.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_leadrep")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_p = ROOT / "data" / "test_leadrep.db"
if _p.exists():
    _p.unlink()

from app.db import init_db

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


async def main():
    await init_db()
    from app.engine.manager import ENGINE

    sent: list[str] = []
    async def fake_report(tenant_id, text):
        sent.append(text)
    ENGINE._send_plain_report = fake_report

    # ── 1. Пайплайн отказал (ровно наш боевой случай) → владелец УЗНАЁТ причину ──
    async def refuse(tenant_id):
        return {"error": "у этого кабинета подключено несколько MAX-номеров "
                         "(+79055535869 (id=1), +79152318888 (id=4)) — непонятно, "
                         "с какого слать. Выберите командой /leads_account"}
    ENGINE.max_run_lead_pipeline = refuse
    sent.clear()
    res = await ENGINE._lead_pipeline_reported(1)
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    check("отказ пайплайна дошёл до владельца (раньше терялся)", len(sent) == 1)
    check("в сообщении есть ПРИЧИНА, а не общая фраза",
          sent and "несколько MAX-номеров" in sent[0])
    check("сказано прямо, что рассылка не отправлена",
          sent and "НЕ отправлена" in sent[0])
    check("результат возвращается наверх", res.get("error"))

    # ── 2. Успешный проход тоже виден: сколько ушло ──
    async def succeed(tenant_id):
        return {"offers_sent": 25, "offers_failed": 2, "batch_size": 27,
                "daily_cap": 100, "import": {"new_leads": 7}}
    ENGINE.max_run_lead_pipeline = succeed
    sent.clear()
    await ENGINE._lead_pipeline_reported(1)
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    check("успех тоже сообщается владельцу", len(sent) == 1)
    check("в отчёте — сколько разослано", sent and "25" in sent[0])
    check("в отчёте — недоставленные", sent and "2" in sent[0])
    check("в отчёте — сколько новых контактов найдено", sent and "7" in sent[0])

    # ── 3. Нечего слать (лимит исчерпан) → НЕ дёргаем человека попусту ──
    async def nothing(tenant_id):
        return {"skipped": "дневной лимит (100) уже исчерпан на сегодня"}
    ENGINE.max_run_lead_pipeline = nothing
    sent.clear()
    await ENGINE._lead_pipeline_reported(1)
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    check("штатный пропуск НЕ спамит владельца", len(sent) == 0)

    # ── 4. Исключение внутри пайплайна не съедается тишиной ──
    async def boom(tenant_id):
        raise RuntimeError("MAX отвалился посреди прохода")
    ENGINE.max_run_lead_pipeline = boom
    sent.clear()
    res = await ENGINE._lead_pipeline_reported(1)
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    check("падение пайплайна не роняет планировщик", isinstance(res, dict))
    check("о падении владельцу сообщили", len(sent) == 1 and "MAX отвалился" in sent[0])

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    return 1 if fail else 0


sys.exit(asyncio.run(main()))
