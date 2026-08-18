# -*- coding: utf-8 -*-
"""ЛИЧНАЯ ПАНЕЛЬ КОНТАКТОВ В ГЛАВНОМ БОТЕ (только владелец сервиса).

Просьба 10.08: «@zayavki_spectech_reg_bot — это же главный бот, логичнее в него
всех лидов складывать; и там кнопку выгрузки лидов, подключить аккаунт WhatsApp,
MAX, TG — но только для меня».

Почему панель именно в главном боте: кабинет обслуживает ОДНУ контору, а
владелец сервиса ведёт несколько, и контакты у него разбросаны по разным — в
кабинете он физически не увидит всю базу.

Главное, что проверяется: посторонний до панели не добирается никаким путём.

Запуск: .venv/Scripts/python.exe tests/test_main_bot_leads_panel.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_regleads.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_regleads")
os.environ["ADMIN_TG_IDS"] = "6171573474"          # владелец сервиса
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_regleads.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform
from app.registrar import bot as reg

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")

ME = 6171573474        # владелец сервиса
STRANGER = 4242        # посторонний


class FakeUser:
    def __init__(s, uid): s.id = uid; s.first_name = "Т"; s.last_name = ""
class FakeMsg:
    def __init__(s, uid=ME):
        s.from_user = FakeUser(uid); s.text = ""; s.answers = []; s.docs = []
    async def answer(s, text, reply_markup=None, **k):
        s.answers.append((text, reply_markup)); return s
    async def answer_document(s, doc, caption="", **k):
        s.docs.append((doc, caption)); return s
class FakeCB:
    def __init__(s, uid, data):
        s.from_user = FakeUser(uid); s.data = data; s.message = FakeMsg(uid); s.alerts = []
    async def answer(s, text="", show_alert=False):
        s.alerts.append(text)
class FakeState:
    def __init__(s): s.st = None; s.data = {}
    async def clear(s): s.st = None; s.data = {}
    async def set_state(s, v): s.st = v
    async def get_state(s): return s.st
    async def update_data(s, **kw): s.data.update(kw)
    async def get_data(s): return dict(s.data)


def xlsx_rows(data: bytes):
    """Строки из выгруженного Excel: [(колонки...), ...] без шапки."""
    from io import BytesIO
    from openpyxl import load_workbook
    ws = load_workbook(BytesIO(data)).active
    return [[c.value for c in row] for row in ws.iter_rows(min_row=2)]


def xlsx_header(data: bytes):
    from io import BytesIO
    from openpyxl import load_workbook
    return [c.value for c in load_workbook(BytesIO(data)).active[1]]


def btns(markup):
    return [(b.text, b.callback_data or b.url)
            for r in (getattr(markup, "inline_keyboard", None) or []) for b in r]


async def main():
    await init_db()
    async with get_session() as s:
        # Две конторы ЧУЖОГО владельца — их контакты владелец сервиса тоже видит.
        a = await repo.create_tenant(s, owner_tg_id=999001, company_name="Контора А")
        b = await repo.create_tenant(s, owner_tg_id=999002, company_name="Контора Б")
        await repo.set_client_bot(s, a.id, "1:AAA", "kontora_a_bot")
        await repo.set_client_bot(s, b.id, "2:BBB", "kontora_b_bot")
        for i in range(5):
            await repo.upsert_max_lead(s, a.id, f"a{i}", f"Клиент А{i}", "c", "Автокраны",
                                       "текст", 1, platform=Platform.max)
        for i in range(3):
            await repo.upsert_max_lead(s, b.id, f"b{i}", f"Клиент Б{i}", "c", "Самосвалы",
                                       "текст", 1, platform=Platform.telegram)
        aid, bid = a.id, b.id

    print("── 1. Панель показывает контакты ВСЕХ контор ──")
    m = FakeMsg(ME)
    await reg.cmd_leads(m)
    text, kb = m.answers[-1]
    labels = [t for t, _ in btns(kb)]
    check("видно общее число (5 + 3)", "всего 8" in text)
    check("видна контора А", "Контора А" in text)
    check("видна чужая контора Б — владелец сервиса видит все", "Контора Б" in text)
    # 18.08: кнопок ПО КАЖДОЙ конторе больше нет. На четырёх конторах панель
    # превращалась в полтора десятка кнопок, и владелец не мог найти нужную:
    # «просто всех лидов нужно выгрузить сразу одной кнопкой и всем одной
    # кнопкой разослать». Разбивка по конторам осталась ТЕКСТОМ, действий два.
    check("персональных кнопок выгрузки по конторам больше нет",
          sum(1 for _, d in btns(kb)
              if str(d).startswith("leadcsv:") and d != "leadcsv:all") == 0)
    check("есть выгрузка всех одним файлом",
          any(d == "leadcsv:all" for _, d in btns(kb)))
    check("есть кнопка подключения аккаунтов",
          any(d == "leadacc" for _, d in btns(kb)))
    check("рассылка — ОДНОЙ кнопкой на всех",
          any(d == "leadsend:all" for _, d in btns(kb)))
    check("персональных кнопок рассылки по конторам больше нет",
          sum(1 for _, d in btns(kb)
              if str(d).startswith("leadsend:") and d != "leadsend:all") == 0)

    print("\n── 2. Выгрузка одним файлом ──")
    cb = FakeCB(ME, "leadcsv:all")
    await reg.cb_leads_csv(cb)
    check("файл отдан", len(cb.message.docs) == 1)
    rows = xlsx_rows(cb.message.docs[0][0].data)
    check("в файле контакты обеих контор", len(rows) == 8)
    pfs = {r[0] for r in rows}
    check("есть и MAX, и Telegram", pfs == {"MAX", "Telegram"})

    print("\n── 3. Выгрузка по одной конторе ──")
    cb2 = FakeCB(ME, f"leadcsv:{bid}")
    await reg.cb_leads_csv(cb2)
    rows2 = xlsx_rows(cb2.message.docs[0][0].data)
    check("только контакты этой конторы", len(rows2) == 3)

    print("\n── 4. Экран МОИХ аккаунтов (а не контор) ──")
    # Замечание владельца 10.08: «здесь не должно быть ничего [про конторы].
    # Мне нужно, чтобы я авторизовывался под своими номерами». Раньше экран
    # показывал список контор-партнёров и вёл в их кабинеты — не то.
    cb3 = FakeCB(ME, "leadacc")
    await reg.cb_leads_accounts(cb3)
    t3, kb3 = cb3.message.answers[-1]
    check("конторы-партнёры на экране НЕ упоминаются",
          "Контора А" not in t3 and "Контора Б" not in t3)
    check("ссылок в чужие кабинеты нет",
          not any(str(d).startswith("https://t.me/kontora_") for _, d in btns(kb3)))
    check("ровно три слота — MAX, Telegram, WhatsApp",
          sum(1 for _, d in btns(kb3) if str(d).startswith("myacc:")) == 3)
    check("названы все три мессенджера",
          all(w in t3 for w in ("MAX", "Telegram", "WhatsApp")))
    check("сказано, что это номера для рассылки", "рассылк" in t3.lower())

    print("\n── 4б. Подключение своего номера ──")
    cb4 = FakeCB(ME, "myacc:telegram")
    st = FakeState()
    await reg.cb_my_account_start(cb4, st)
    check("бот просит номер телефона",
          any("номер" in a.lower() for a, _ in cb4.message.answers))
    check("состояние ввода номера включено", st.st is not None)

    m_bad_phone = FakeMsg(ME); m_bad_phone.text = "не номер"
    await reg.my_account_phone(m_bad_phone, st)
    check("мусор вместо номера отбит с подсказкой",
          "не похоже на номер" in m_bad_phone.answers[-1][0].lower())

    check("есть кнопка «Поделиться номером»",
          any("Поделиться" in getattr(b, "text", "")
              for row in (getattr(cb4.message.answers[0][1], "keyboard", None) or [])
              for b in row))

    # ГЛАВНОЕ: общий обработчик не должен съедать шаги диалога. Именно это
    # сломалось вживую 10.08 — человек прислал номер и получил «Не понял
    # команду. Нажмите /start», потому что catch-all объявлен ВЫШЕ по файлу.
    #
    # 17.08: проверка усилена. Раньше «не перехватывает» означало обычный
    # `return`, и тест на это же и смотрел — но в aiogram 3 `return` НЕ
    # передаёт апдейт дальше: сообщение просто пропадало. Молчание хендлера
    # выглядело правильным поведением, а на деле коды подтверждения терялись
    # (боевые потери 17.08: код Telegram 59971, коды MAX 264763 и 656481).
    # Единственный способ пробросить апдейт следующему обработчику —
    # raise SkipHandler(), его и ждём.
    from aiogram.dispatcher.event.bases import SkipHandler
    busy = FakeState(); await busy.set_state(reg.MyAcc.phone)
    m_num = FakeMsg(ME); m_num.text = "+7 905 553-58-69"
    skipped = False
    try:
        await reg.catch_pasted_token(m_num, busy)
    except SkipHandler:
        skipped = True
    check("во время диалога общий обработчик ПРОБРАСЫВАЕТ апдейт дальше "
          "(SkipHandler), а не глотает его", skipped)
    check("и сам при этом ничего не отвечает", m_num.answers == [])

    idle = FakeState()
    m_junk = FakeMsg(ME); m_junk.text = "просто текст"
    await reg.catch_pasted_token(m_junk, idle)
    check("вне диалога общий обработчик по-прежнему подсказывает",
          m_junk.answers and "/start" in m_junk.answers[-1][0])

    print("\n── 4б-2. Номер УЖЕ в системе — берём его, а не отказываем ──")
    # Живой случай 10.08: владелец прислал свой номер, а он уже подключён как
    # рабочий в другой конторе. Раньше бот отвечал «🚫 занят» и упирался.
    # Требовать привязать тот же номер второй раз нельзя: в мессенджере на номер
    # приходится ОДНО связанное устройство, вторая привязка выбьет рабочую сессию.
    from app.models import AccountStatus
    async with get_session() as s:
        busy = await repo.add_account(s, aid, Platform.max, "+79055535869")
        await repo.set_account_status(s, busy.id, AccountStatus.active)
        busy_id = busy.id
    st2 = FakeState(); await st2.update_data(platform="max")
    m_busy = FakeMsg(ME); m_busy.text = "+7 905 553-58-69"
    await reg.my_account_phone(m_busy, st2)
    reply = m_busy.answers[-1][0]
    check("отказа «номер занят» больше нет", "🚫" not in reply)
    check("номер закреплён за рассылкой, а не продублирован",
          "закреплён" in reply.lower() or "готов" in reply.lower())
    async with get_session() as s:
        sender = await repo.get_lead_sender(s, Platform.max)
        n_acc = len(await repo.list_accounts(s, aid, Platform.max))
    check("рассылочным назначен ИМЕННО существующий аккаунт",
          sender is not None and sender.id == busy_id)
    check("второй аккаунт с тем же номером НЕ создан", n_acc == 1)

    print("\n── 4в. Служебная контора не мешает панели контактов ──")
    m3 = FakeMsg(ME)
    await reg.cmd_leads(m3)
    check("контора без контактов в списке не показывается",
          repo.SERVICE_TENANT_NAME not in m3.answers[-1][0])

    print("\n── 5. Посторонний не проходит НИКАКИМ путём ──")
    m_bad = FakeMsg(STRANGER)
    await reg.cmd_leads(m_bad)
    check("команда /leads постороннему молчит", m_bad.answers == [])

    for data, handler in (("leads_panel", reg.cb_leads_panel),
                          ("leadcsv:all", reg.cb_leads_csv),
                          (f"leadcsv:{aid}", reg.cb_leads_csv),
                          ("leadacc", reg.cb_leads_accounts)):
        c = FakeCB(STRANGER, data)
        await handler(c)
        check(f"«{data}» посторонним закрыт",
              not c.message.answers and not c.message.docs
              and any("недоступно" in (a or "").lower() for a in c.alerts))

    print("\n── 5б. Вызовы движка сходятся по сигнатурам ──")
    # Живой сбой 10.08: «max_begin_login() missing 1 required positional argument:
    # 'is_source'». Ошибка вылезла ТОЛЬКО при реальном нажатии, потому что вызов
    # прячется за FSM и сетью — юнит-тесты его не трогают. Проверяем статически:
    # каждый вызов метода движка из главного бота обязан передавать все
    # обязательные аргументы.
    import inspect, re as _re, pathlib as _pl
    from app.engine.manager import ENGINE as _ENG
    from app.engine import telegram_adapter as _tg
    _src = _pl.Path("app/registrar/bot.py").read_text(encoding="utf-8")
    _bad = []
    for _obj, _pat in ((_ENG, r"ENGINE\.(\w+)\(([^)]*)\)"), (_tg, r"\btg\.(\w+)\(([^)]*)\)")):
        for _m in _re.finditer(_pat, _src, _re.S):
            _name, _args = _m.group(1), _m.group(2)
            _fn = getattr(_obj, _name, None)
            if _fn is None:
                _bad.append(f"{_name}: метода нет"); continue
            _req = [p for p in inspect.signature(_fn).parameters.values()
                    if p.default is p.empty
                    and p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)]
            _pos = len([a for a in _args.split(",")
                        if a.strip() and "=" not in a.split("(")[0]])
            _kw = set(_re.findall(r"(\w+)\s*=", _args))
            _miss = [p.name for p in _req[_pos:] if p.name not in _kw]
            if _miss:
                _bad.append(f"{_name}: не хватает {_miss}")
    check(f"все вызовы движка полные (проблем: {len(_bad)})", not _bad)
    if _bad:
        for b in _bad:
            print("       ", b)

    print("\n── 6. Пустая база не роняет панель ──")
    async with get_session() as s:
        from app.models import MaxLead
        from sqlalchemy import delete as _delete
        await s.execute(_delete(MaxLead))
    m2 = FakeMsg(ME)
    await reg.cmd_leads(m2)
    check("показан понятный текст вместо ошибки",
          "пуста" in m2.answers[-1][0].lower())

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
