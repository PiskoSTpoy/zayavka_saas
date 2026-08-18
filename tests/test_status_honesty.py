# -*- coding: utf-8 -*-
"""ЭКРАН «📊 СТАТУС» НЕ ДОЛЖЕН ВРАТЬ ПРО ЖИВОСТЬ АККАУНТА.

Разбор 09.08. Владелец был уверен, что MAX +79055535869 у него подключён:
в «Статусе» стояло «MAX +79055535869 — active». На деле аккаунт не работал ВООБЩЕ —
сессии pymax на диске не было (папки data/max_cache/1 не существует), и
_start_tenant_max молча пропускал его строкой:

    if not os.path.exists(os.path.join(wd, "session.db")):
        continue

Ни строки в логе, ни слова владельцу. Из-за этого лидогенерация «не работала» и
никто не мог понять почему: экран показывал БАЗУ (флаг active), а не РЕАЛЬНОСТЬ.

Тут проверяем оба конца этой дыры:
  1) ENGINE.account_live отвечает по фактическим воркерам движка;
  2) экран «Статус» показывает 🔴 для аккаунта, которого движок не поднял,
     даже если в базе он active.

Запуск: .venv/Scripts/python.exe tests/test_status_honesty.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_status.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_status")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_p = ROOT / "data" / "test_status.db"
if _p.exists():
    _p.unlink()

from app.db import init_db, get_session
from app import repo
from app.models import Platform, AccountStatus

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class FakeUser:
    def __init__(self, uid): self.id = uid; self.first_name = "Тест"; self.last_name = ""


class FakeMsg:
    def __init__(self, uid=100):
        self.from_user = FakeUser(uid); self.answers = []
    async def answer(self, text, reply_markup=None, **kw):
        self.answers.append((text, reply_markup)); return FakeMsg(self.from_user.id)


class FakeCB:
    def __init__(self, uid=100, data=""):
        self.from_user = FakeUser(uid); self.data = data; self.message = FakeMsg(uid)
    async def answer(self, text="", show_alert=False): pass


async def main():
    await init_db()
    from app.tenant import client_bot as CB
    from app.engine.manager import ENGINE

    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=100, company_name="СпецТех")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        # Два MAX-номера в статусе active — как у тенанта 1 в бою.
        live = await repo.add_account(s, tid, Platform.max, "+79000000001")
        dead = await repo.add_account(s, tid, Platform.max, "+79000000002")
        await repo.set_account_status(s, live.id, AccountStatus.active)
        await repo.set_account_status(s, dead.id, AccountStatus.active)
        live_id, dead_id = live.id, dead.id

    # ── 1. account_live отвечает по РЕАЛЬНЫМ воркерам, а не по базе ──
    ENGINE._max_workers.pop(live_id, None); ENGINE._max_workers.pop(dead_id, None)
    check("оба в базе active, но воркеров нет → account_live=False для обоих",
          not ENGINE.account_live(live_id, Platform.max)
          and not ENGINE.account_live(dead_id, Platform.max))

    # account_live() для MAX теперь смотрит на .started, а не на присутствие
    # в словаре (разбор 17.08 — зомби-запись после обрыва раньше считалась
    # вечно живой) — простой object() этого не отражает, нужен .started=True.
    ENGINE._max_workers[live_id] = type("W", (), {"started": True})()  # поднят один
    check("поднятый аккаунт → account_live=True", ENGINE.account_live(live_id, Platform.max))
    check("непроснувшийся аккаунт → account_live=False (в базе всё ещё active)",
          not ENGINE.account_live(dead_id, Platform.max))
    check("чужая платформа того же id не считается живой",
          not ENGINE.account_live(live_id, Platform.whatsapp))

    # ── 2. Экран «Статус» показывает РЕАЛЬНОСТЬ ──
    cb = FakeCB(100, "status")
    await CB.status(cb, tid, is_owner=True)
    txt = cb.message.answers[-1][0]

    check("живой номер помечен «в сети»", "+79000000001" in txt and "🟢" in txt)
    check("мёртвый номер помечен «не в сети»", "🔴" in txt)
    check("для мёртвого НЕ пишем «active» (это и вводило в заблуждение)",
          "+79000000002 — active" not in txt)
    check("есть внятная подсказка, что делать",
          "переподключите" in txt.lower() or "Подключить аккаунт" in txt)
    check("предупреждение говорит прямо: рассылка НЕ идёт",
          "рассылка НЕ идёт" in txt or "рассылка не идёт" in txt.lower())

    # ── 3. Когда все живы — никакой красной паники на экране ──
    ENGINE._max_workers[dead_id] = type("W", (), {"started": True})()
    cb2 = FakeCB(100, "status")
    await CB.status(cb2, tid, is_owner=True)
    txt2 = cb2.message.answers[-1][0]
    check("оба подняты → красного предупреждения нет", "🔴" not in txt2)
    check("оба подняты → оба зелёные", txt2.count("🟢") == 2)

    # ── 4. awaiting_code показывается отдельно, а не как «не в сети» ──
    async with get_session() as s:
        pend = await repo.add_account(s, tid, Platform.whatsapp, "+79000000003")
        await repo.set_account_status(s, pend.id, AccountStatus.awaiting_code)
    cb3 = FakeCB(100, "status")
    await CB.status(cb3, tid, is_owner=True)
    txt3 = cb3.message.answers[-1][0]
    check("незавершённая привязка помечена отдельно (⏳), а не как сбой",
          "⏳" in txt3 and "привязка не завершена" in txt3)

    ENGINE._max_workers.pop(live_id, None); ENGINE._max_workers.pop(dead_id, None)
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    return 1 if fail else 0


sys.exit(asyncio.run(main()))
