# -*- coding: utf-8 -*-
"""СУТОЧНЫЙ ДАЙДЖЕСТ КОНТАКТОВ С ПОДТВЕРЖДЕНИЕМ РАССЫЛКИ.

Просьба владельца 10.08: «пусть выгрузка идёт раз в день, с подтверждением
раскида от моего лица через главного бота».

Что было до этого: вечерний планировщик звал _lead_pipeline_reported, и тот
рассылал холодные сообщения САМ, ни у кого не спрашивая — от лица владельца и
с его личного номера. Теперь без нажатия кнопки не уходит ничего.

Главное, что здесь проверяется: дайджест сам по себе НЕ рассылает, кнопку может
нажать только владелец конторы, повторное нажатие невозможно.

Запуск: .venv/Scripts/python.exe tests/test_lead_digest.py"""
import asyncio, os, sys, pathlib, datetime as dt
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
# Режим БЕЗ супер-админа: сервис работает как одиночный кабинет, где владелец
# конторы сам себе хозяин и рассылает собственным лидам. Этот файл проверяет саму
# лидогенерацию, а не права доступа — их закрывает tests/test_admin_only_leads.py
# на боевой конфигурации (ADMIN_TG_IDS задан).
# Задаём ЯВНО: без этой строки config подхватывал ADMIN_TG_IDS из боевого .env, и
# результат теста зависел от содержимого рабочего конфига.
os.environ["ADMIN_TG_IDS"] = ""
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_digest2.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_digest2")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_digest2.db"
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

OWNER = 7001
STRANGER = 7002


class FakeMainBot:
    """Главный бот: записываем, что и кому ушло."""
    def __init__(self):
        self.docs = []
        self.msgs = []
    async def send_document(self, chat_id, doc, caption="", reply_markup=None):
        self.docs.append({"chat_id": chat_id, "file": doc, "caption": caption,
                          "markup": reply_markup})
    async def send_message(self, chat_id, text, **kw):
        self.msgs.append((chat_id, text))


class SpyMaxWorker:
    """MAX-воркер: считает, сколько холодных сообщений реально отправлено."""
    def __init__(self):
        self.started = self._started = True
        self.sent = []
    async def fetch_senders(self, group_id, since_days=30, limit=300):
        return []
    async def send_dm(self, uid, text):
        self.sent.append((uid, text))
        return True
    async def list_groups(self): return []
    async def stop(self): self.started = self._started = False


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=OWNER, company_name="ДайджестТест")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_client_bot(s, tid, "111:AAA", "digest_bot")
        acc = await repo.add_account(s, tid, Platform.max, "+70000007001")
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        await repo.set_lead_outreach_account_id(s, tid, aid)
        await repo.set_lead_daily_cap(s, tid, 5)
        for i in range(9):
            await repo.upsert_max_lead(s, tid, f"u{i}", f"Клиент {i}", "c1",
                                       "Автокраны МСК", "нужен кран", 2,
                                       platform=Platform.max)

    spy = SpyMaxWorker()
    ENGINE._max_workers[aid] = spy
    ENGINE._acc_tenant[aid] = tid
    # Боевая пауза между холодными личными сообщениями — 30–90 секунд. Сам
    # механизм пауз тут не проверяется (для этого он и вынесен в константу),
    # а ждать реальные минуты в тесте бессмысленно.
    ENGINE.LEAD_DM_PAUSE = (0, 0)

    from app.registrar import bot as reg
    main_bot = FakeMainBot()
    reg.set_main_bot(main_bot)

    print("── 1. Дайджест уходит владельцу файлом ──")
    res = await ENGINE.send_lead_digest(tid)
    check("доставлено через главного бота", res.get("sent_via") == "main_bot")
    check("ушёл ровно один документ", len(main_bot.docs) == 1)
    d = main_bot.docs[0]
    check("адресат — владелец", d["chat_id"] == OWNER)
    from io import BytesIO
    from openpyxl import load_workbook
    check("в файле все контакты + шапка",
          load_workbook(BytesIO(d["file"].data)).active.max_row == 10)
    check("файл — настоящий Excel, а не CSV", d["file"].filename.endswith(".xlsx"))
    check("в тексте есть счётчик новых за сутки", "Новых за сутки" in d["caption"])
    check("в тексте видно, сколько уйдёт (лимит 5, а лидов 9)", "(5)" in str(
          [b.text for r in d["markup"].inline_keyboard for b in r]))
    check("есть кнопка подтверждения",
          any(b.callback_data == f"leadsend:{tid}"
              for r in d["markup"].inline_keyboard for b in r))
    check("есть кнопка отказа",
          any(b.callback_data == f"leadskip:{tid}"
              for r in d["markup"].inline_keyboard for b in r))

    print("\n── 2. САМ дайджест не рассылает ничего ──")
    check("холодных сообщений не отправлено (это и просил владелец)", spy.sent == [])

    print("\n── 3. Нажать может только владелец ──")

    class FakeUser:
        def __init__(s, uid): s.id = uid
    class FakeMsg:
        def __init__(s): s.answers = []; s.markup_cleared = False
        async def answer(s, text, **kw): s.answers.append(text); return s
        async def edit_reply_markup(s, reply_markup=None): s.markup_cleared = True
    class FakeCB:
        def __init__(s, uid, data): s.from_user = FakeUser(uid); s.data = data
        alerts = None
        def __init_subclass__(cls): pass
        async def answer(s, text="", show_alert=False):
            if not hasattr(s, "alerts") or s.alerts is None: s.alerts = []
            s.alerts.append(text)

    cb_bad = FakeCB(STRANGER, f"leadsend:{tid}")
    cb_bad.message = FakeMsg(); cb_bad.alerts = []
    await reg.cb_leads_send(cb_bad)
    check("посторонний рассылку не запустил", spy.sent == [])
    # Текст отказа стал единым для раздела: «рассылка доступна только владельцу
    # сервиса». Раньше было «это не ваша компания» — формулировка от старой
    # проверки can_manage_tenant, которую как раз и заменили (см. _may_run_outreach).
    check("посторонний получил внятный отказ",
          any("владельцу сервиса" in (a or "").lower() for a in cb_bad.alerts))

    print("\n── 4. Владелец подтверждает — рассылка идёт ──")
    cb_ok = FakeCB(OWNER, f"leadsend:{tid}")
    cb_ok.message = FakeMsg(); cb_ok.alerts = []
    await reg.cb_leads_send(cb_ok)
    check("сообщения ушли", len(spy.sent) > 0)
    check("не больше дневного лимита (5)", len(spy.sent) <= 5)
    check("кнопки убраны — повторно не нажать", cb_ok.message.markup_cleared is True)
    check("владельцу отчитались о числе отправленных",
          any("Отправлено предложений" in a for a in cb_ok.message.answers))

    print("\n── 5. Отмеченные как «написали» второй раз не получат ──")
    before = len(spy.sent)
    cb_again = FakeCB(OWNER, f"leadsend:{tid}")
    cb_again.message = FakeMsg(); cb_again.alerts = []
    await reg.cb_leads_send(cb_again)
    check("дневной лимит исчерпан — повторно не рассылаем",
          len(spy.sent) == before)

    print("\n── 6. Кнопка «Не сегодня» ничего не запускает ──")
    async with get_session() as s:
        await repo.set_lead_daily_cap(s, tid, 50)      # лимит больше не мешает
    before2 = len(spy.sent)
    cb_no = FakeCB(OWNER, f"leadskip:{tid}")
    cb_no.message = FakeMsg(); cb_no.alerts = []
    await reg.cb_leads_skip(cb_no)
    check("отказ не отправил ни одного сообщения", len(spy.sent) == before2)
    check("кнопки убраны и после отказа", cb_no.message.markup_cleared is True)

    print("\n── 7. Подделанный номер конторы отбит ──")
    cb_forge = FakeCB(OWNER, "leadsend:99999")
    cb_forge.message = FakeMsg(); cb_forge.alerts = []
    await reg.cb_leads_send(cb_forge)
    check("чужой tenant_id не проходит", len(spy.sent) == before2)

    print("\n── 8. Двойное нажатие не рассылает дважды ──")
    # Снятие клавиатуры происходит уже ПОСЛЕ старта рассылки, поэтому два
    # быстрых тапа (или тап с двух устройств) успевали запустить пайплайн дважды:
    # человек получал холодное сообщение два раза, а номер — двойной риск бана.
    async with get_session() as s:
        await repo.set_lead_daily_cap(s, tid, 50)
        for i in range(20, 26):
            await repo.upsert_max_lead(s, tid, f"d{i}", f"Двойной {i}", "c1",
                                       "Автокраны МСК", "текст", 1,
                                       platform=Platform.max)
    spy.sent.clear()
    ENGINE.LEAD_DM_PAUSE = (0.05, 0.05)      # даём обеим корутинам пересечься
    c1 = FakeCB(OWNER, f"leadsend:{tid}"); c1.message = FakeMsg(); c1.alerts = []
    c2 = FakeCB(OWNER, f"leadsend:{tid}"); c2.message = FakeMsg(); c2.alerts = []
    await asyncio.gather(reg.cb_leads_send(c1), reg.cb_leads_send(c2))
    uids = [u for u, _ in spy.sent]
    check(f"ни одного повторного адресата при двойном нажатии (отправлено {len(uids)})",
          len(uids) == len(set(uids)))
    check("второе нажатие честно сказало, что рассылка уже идёт",
          any("уже идёт" in a for a in (c1.message.answers + c2.message.answers)))
    ENGINE.LEAD_DM_PAUSE = (0, 0)

    print("\n── 9. Спецсимволы в названии конторы не ломают отправку ──")
    async with get_session() as s:
        t2 = await repo.get_tenant(s, tid)
        t2.company_name = "ООО <Спецтех> & Ко"
    reg.set_main_bot(main_bot)
    main_bot.docs.clear()
    await ENGINE.send_lead_digest(tid)
    cap = main_bot.docs[-1]["caption"] if main_bot.docs else ""
    check("угловые скобки экранированы — сообщение валидно для Telegram",
          "&lt;Спецтех&gt;" in cap and "<Спецтех>" not in cap)
    check("амперсанд экранирован", "&amp;" in cap)

    print("\n── 10. Витрина не поднята — уходит в кабинет ──")
    reg.set_main_bot(None)
    from app.tenant import runner as rn
    delivered = {}
    async def fake_doc(tenant_id, data, filename, caption="", markup=None):
        delivered.update(tenant_id=tenant_id, filename=filename, size=len(data))
        return True
    orig = rn.RUNNER.send_document_to_owner
    rn.RUNNER.send_document_to_owner = fake_doc
    res2 = await ENGINE.send_lead_digest(tid)
    rn.RUNNER.send_document_to_owner = orig
    check("фолбэк сработал через кабинет", res2.get("sent_via") == "cabinet")
    check("файл не пустой", delivered.get("size", 0) > 100)

    ENGINE._max_workers.pop(aid, None)
    ENGINE._acc_tenant.pop(aid, None)
    reg.set_main_bot(None)
    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
