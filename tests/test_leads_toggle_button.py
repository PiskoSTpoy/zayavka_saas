# -*- coding: utf-8 -*-
"""ЗАПУСК РАССЫЛКИ ЛИДАМ ОДНОЙ КНОПКОЙ (боевые разборы 18.08).

История правок за один день — важно, чтобы её не откатили обратно:

1. Выключенный автооффер сообщал о себе так: кнопка «Разослать» отвечала
   «Пропущено: outreach отключён (/leads_resume, чтобы включить)». Но
   /leads_resume объявлена ТОЛЬКО в кабинет-ботах клиентов — в главном боте
   её нет, и на ввод команды прилетало «Не понял команду. Нажмите /start».
   Владелец оказывался в тупике: бот звал команду, которой у него не существует.

2. Первая попытка починки — отдельный тумблер «Включить/Остановить» рядом с
   «Разослать». Стало хуже: владелец сказал «слишком много кнопок, почему не
   идёт рассылка». Он включал тумблер и ждал отправки, а её запускала ДРУГАЯ
   кнопка — два действия там, где нужно одно.

3. Вдобавок каждая перерисовка панели слала НОВОЕ сообщение. В чате копились
   копии, у каждой свои кнопки с зафиксированным состоянием: нажатие
   «включить» из копии выше по чату фактически ВЫКЛЮЧАЛО (в логе 15:40:36 и
   15:40:51 два «ОСТАНОВЛЕН» подряд, хотя человек включал).

Итоговое поведение, которое здесь и закреплено:
  • «📨 Разослать» САМА снимает паузу и отправляет — одно действие;
  • отдельная кнопка есть только чтобы ПОСТАВИТЬ НА ПАУЗУ, и только когда
    рассылка не на паузе;
  • панель обновляется НА МЕСТЕ (edit), а не плодит копии.

Запуск: .venv/Scripts/python.exe tests/test_leads_toggle_button.py"""
import asyncio, os, sys, pathlib, inspect
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///" + str(ROOT / "data" / "test_leadtoggle.db")
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_leadtoggle")
os.environ["ADMIN_TG_IDS"] = "777"
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_leadtoggle.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform
import app.registrar.bot as rb

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print("  [OK] " + name)
    else:
        fail += 1
        print("  [FAIL] " + name)


class FakeTarget:
    def __init__(self):
        self.answers = []      # новые сообщения
        self.edits = []        # правки на месте

    async def answer(self, text, reply_markup=None, **kw):
        self.answers.append((text, reply_markup))

    async def edit_text(self, text, reply_markup=None, **kw):
        self.edits.append((text, reply_markup))

    async def edit_reply_markup(self, reply_markup=None, **kw):
        pass


class FakeCB:
    def __init__(self, data, uid=777):
        self.data = data
        self.from_user = type("U", (), {"id": uid})()
        self.message = FakeTarget()
        self.alerts = []

    async def answer(self, text="", show_alert=False):
        if text:
            self.alerts.append(text)


def buttons_of(markup):
    out = []
    for row in (getattr(markup, "inline_keyboard", None) or []):
        for b in row:
            out.append((getattr(b, "text", ""), getattr(b, "callback_data", "")))
    return out


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=555, company_name="ООО «Тест»")
        tid = t.id
        await repo.upsert_max_lead(s, tid, "u1", "Иван", "c1", "Краны", "текст", 3,
                                   platform=Platform.telegram, username="ivan")

    print("-- 1. На паузе: лишних кнопок нет, только «Разослать» --")
    async with get_session() as s:
        await repo.set_lead_outreach_enabled(s, tid, False)
    tgt = FakeTarget()
    await rb._render_leads_panel(tgt, 777)
    text, markup = tgt.answers[-1]
    btns = buttons_of(markup)
    check("одна кнопка «Разослать ВСЕМ» вместо кнопки на каждую контору",
          any(b[1] == "leadsend:all" for b in btns))
    check("персональных кнопок «Разослать — <контора>» больше нет",
          not any(b[1] == f"leadsend:{tid}" for b in btns))
    check("выгрузка тоже одна на всех",
          any(b[1] == "leadcsv:all" for b in btns)
          and not any(b[1] == f"leadcsv:{tid}" for b in btns))
    check("кнопки «Включить рассылку» БОЛЬШЕ НЕТ (это был лишний шаг)",
          not any("Включить рассылку" in b[0] for b in btns))
    check("кнопки «Остановить» на паузе нет — останавливать нечего",
          not any(str(b[1]).startswith("leadtoggle:off") for b in btns))
    check("состояние паузы видно в тексте", "на паузе" in text)

    print("\n-- 2. «Разослать» САМА снимает паузу (одно действие) --")
    src_send = inspect.getsource(rb.cb_leads_send)
    check("обработчик сам включает автооффер перед отправкой",
          "set_lead_outreach_enabled" in src_send)
    check("делает это только если стоит пауза",
          "is_lead_outreach_enabled" in src_send)

    print("\n-- 3. Когда рассылка идёт — есть чем поставить на паузу --")
    async with get_session() as s:
        await repo.set_lead_outreach_enabled(s, tid, True)
    tgt2 = FakeTarget()
    await rb._render_leads_panel(tgt2, 777)
    text2, markup2 = tgt2.answers[-1]
    btns2 = buttons_of(markup2)
    check("появилась ОДНА кнопка «Остановить рассылку» на всю панель",
          any(b[1] == "leadtoggle:off:all" for b in btns2))
    check("строки про паузу в тексте нет — лишний шум убран",
          "на паузе" not in text2)

    print("\n-- 4. Пауза ставится и снимается, панель правится НА МЕСТЕ --")
    cb = FakeCB("leadtoggle:off:all")
    await rb.cb_leads_toggle(cb)
    async with get_session() as s:
        on = await repo.is_lead_outreach_enabled(s, tid)
    check("рассылка поставлена на паузу", on is False)
    check("панель обновлена ПРАВКОЙ, а не новым сообщением "
          "(иначе копятся копии со старыми кнопками)",
          len(cb.message.edits) == 1 and cb.message.answers == [])
    check("владельцу подтвердили остановку",
          any("останов" in a.lower() or "пауз" in a.lower() for a in cb.alerts))

    print("\n-- 5. Посторонним недоступно --")
    cb3 = FakeCB("leadtoggle:off:all", uid=999)
    await rb.cb_leads_toggle(cb3)
    check("чужому отказано", any("недоступно" in a.lower() for a in cb3.alerts))

    print("\n-- 6. Подсказка не зовёт несуществующую команду --")
    from app.engine import manager as mgr
    src = inspect.getsource(mgr.EngineManager._max_run_lead_pipeline)
    code_lines = [ln for ln in src.splitlines()
                  if ln.strip() and not ln.strip().startswith("#")]
    check("«/leads_resume» в подсказке главного бота нет",
          not any("/leads_resume" in ln for ln in code_lines))

    print("\n-- 7. Регресс: /leads_resume в кабинет-ботах осталась --")
    import app.tenant.client_bot as cbmod
    names = [getattr(h.callback, "__name__", "") for h in cbmod.router.message.handlers]
    check("cmd_leads_resume по-прежнему живёт в кабинет-боте",
          "cmd_leads_resume" in names)

    await dispose()
    print("\nИТОГ: OK=%d FAIL=%d" % (ok, fail))
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
