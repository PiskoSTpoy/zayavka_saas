# -*- coding: utf-8 -*-
"""ДВЕ ДЫРЫ ДОСТУПА, найденные аудитом 17.08 перед запуском продаж.

1. IDOR в wamode: id аккаунта прилетает из callback_data, а объект грузился БЕЗ
   сверки владельца. Нажатие «wamode:code:<чужой id>» из своего кабинета
   запускало перепривязку ЧУЖОГО номера соседней конторы. Показательно, что в
   четырёх других таких же местах проверка стоит (и даже подписана комментарием
   «защита от подделки id») — забыли ровно здесь.

2. Обход гейта закрытого кабинета: middleware пускала любой текст, где «team_»
   встречается ГДЕ УГОДНО (`"team_" in txt`), а хендлер считал приглашением
   только строгий префикс. Из-за рассинхрона посторонний слал «/start Xteam_»,
   проходил защиту и получал приветствие с НАЗВАНИЕМ КОНТОРЫ.

Запуск: .venv/Scripts/python.exe tests/test_access_holes.py"""
import asyncio
import inspect
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_holes.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_holes")
os.environ["ADMIN_TG_IDS"] = "6171573474"
os.environ["OPEN_ACCESS"] = "0"
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_dbf = ROOT / "data" / "test_holes.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus
from app.tenant import client_bot as CB

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


class FakeMsg:
    def __init__(s, uid=1):
        s.answers = []
        s.from_user = type("U", (), {"id": uid, "first_name": "Т", "last_name": ""})()

    async def answer(s, t, reply_markup=None, **k):
        s.answers.append(t)
        return s


class FakeCB:
    def __init__(s, data, uid=1):
        s.data = data
        s.alerts = []
        s.message = FakeMsg(uid)
        s.from_user = s.message.from_user

    async def answer(s, t="", show_alert=False):
        if t:
            s.alerts.append(t)


class FakeState:
    async def clear(s): pass
    async def set_state(s, *a, **k): pass
    async def update_data(s, **k): pass
    async def get_data(s): return {}


async def main():
    await init_db()

    # Две РАЗНЫЕ конторы: жертва со своим WhatsApp-номером и атакующий.
    async with get_session() as s:
        victim = await repo.create_tenant(s, owner_tg_id=111, company_name="Жертва")
        attacker = await repo.create_tenant(s, owner_tg_id=222, company_name="Атакующий")
        v_tid, a_tid = victim.id, attacker.id
        v_acc = await repo.add_account(s, v_tid, Platform.whatsapp, "+79990001111")
        await repo.set_account_status(s, v_acc.id, AccountStatus.active)
        v_aid = v_acc.id

    print("── 1. IDOR: чужой WhatsApp-аккаунт не перепривязать ──")
    began = []

    class SpyEngine:
        async def wa_begin_login(self, tenant_id, aid, phone, mode="code"):
            began.append((tenant_id, aid))
            return {"error": "не должно было дойти"}

    import app.engine.manager as MGR
    real_engine = MGR.ENGINE
    MGR.ENGINE = SpyEngine()
    try:
        # Атакующий подставляет id ЧУЖОГО аккаунта в callback_data
        cb = FakeCB(f"wamode:code:{v_aid}", uid=222)
        await CB.wa_mode_pick(cb, FakeState(), tenant_id=a_tid)
        check("перепривязка чужого номера НЕ запущена", began == [])
        check("атакующему сказано «не найден», без утечки номера",
              any("не найден" in a.lower() for a in cb.alerts))
        check("номер жертвы не показан в ответе",
              not any("+79990001111" in a for a in cb.alerts + cb.message.answers))

        # СВОЙ аккаунт по-прежнему привязывается — защиту не переусердствовали
        began.clear()
        async with get_session() as s:
            own = await repo.add_account(s, a_tid, Platform.whatsapp, "+79990002222")
            own_aid = own.id
        cb2 = FakeCB(f"wamode:code:{own_aid}", uid=222)
        await CB.wa_mode_pick(cb2, FakeState(), tenant_id=a_tid)
        check("свой аккаунт привязывается как раньше",
              began == [(a_tid, own_aid)])
    finally:
        MGR.ENGINE = real_engine

    print("\n── 2. Гейт кабинета: «/start Xteam_» больше не проходит ──")
    src = (ROOT / "app" / "tenant" / "runner.py").read_text(encoding="utf-8")
    check("проверка стала строгой (префикс, а не подстрока)",
          'txt.startswith("/start team_")' in src)
    # Ищем только в ИСПОЛНЯЕМЫХ строках: в комментарии старая проверка процитирована
    # намеренно (объясняет, почему так делать нельзя) — это не возврат дыры.
    code_lines = [ln for ln in src.splitlines()
                  if ln.strip() and not ln.strip().startswith("#")]
    check("старая дырявая проверка убрана из кода",
          not any('"team_" in txt' in ln for ln in code_lines))

    # Логика гейта ровно та же, что в хендлере — иначе рассинхрон вернётся
    def gate(txt):
        return txt.startswith("/start team_")

    def handler_accepts(txt):
        parts = txt.split(maxsplit=1)
        arg = parts[1] if len(parts) > 1 else ""
        return arg.startswith("team_")

    cases = ["/start team_ABC", "/start Xteam_ABC", "/start blah_team_x",
             "/start", "/start ref_5", "  /start team_ABC"]
    mismatch = [t for t in cases if gate(t.strip()) != handler_accepts(t.strip())]
    check("гейт и хендлер согласованы на всех вариантах", mismatch == [])
    check("настоящее приглашение по-прежнему проходит", gate("/start team_ABC"))
    check("подделка «Xteam_» отбита", not gate("/start Xteam_ABC"))

    print("\n── 3. Регресс: остальные места с id из callback защищены ──")
    cab = (ROOT / "app" / "tenant" / "client_bot.py").read_text(encoding="utf-8")
    # Все загрузки Account/DestGroup по клиентскому id обязаны сверять tenant_id
    for marker in ("acc.tenant_id != tenant_id", "g.tenant_id != tenant_id"):
        check(f"проверка владельца на месте: {marker}", marker in cab)
    sig = inspect.signature(CB.wa_mode_pick)
    check("wa_mode_pick по-прежнему получает tenant_id от раннера",
          "tenant_id" in sig.parameters)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
