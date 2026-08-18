# -*- coding: utf-8 -*-
"""СБОР КОНТАКТОВ ПО ТРЁМ МЕССЕНДЖЕРАМ И ВСЕМ АККАУНТАМ КОНТОРЫ.

Просьба владельца 10.08: «люди подключают свои аккаунты, раз в день делается
выгрузка тех, кто присылал сообщения в чаты, и складывается в одну таблицу —
с каждого аккаунта. Повторяться они не должны».

До этого сбор умел ТОЛЬКО MAX: методов fetch_senders/send_dm не существовало ни
в telegram_adapter, ни в wa_adapter, а таблица лидов была уникальна по
(tenant_id, external_id) — телеграмный лид с тем же числовым id, что у MAX,
молча не записался бы.

Здесь проверяется главное обещание: один человек — одна строка, даже если он
пишет в пяти чатах, у двух менеджеров и в двух мессенджерах сразу.

Запуск: .venv/Scripts/python.exe tests/test_leads_multiplatform.py"""
import asyncio, os, sys, pathlib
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
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_leadsmp.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_leadsmp")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_leadsmp.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus
from app.engine.manager import ENGINE

ok = fail = 0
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


def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class HistoryWorker:
    """MAX/Telegram: отдают авторов по КОНКРЕТНОМУ чату (читают историю)."""
    def __init__(self, by_chat):
        self.started = self._started = True
        self.by_chat = by_chat
        self.asked = []
    async def fetch_senders(self, group_id, since_days=30, limit=300):
        self.asked.append(group_id)
        if group_id == "boom":
            raise RuntimeError("нет доступа к чату")
        return list(self.by_chat.get(group_id, []))
    async def list_groups(self): return []
    async def stop(self): self.started = self._started = False


class WaWorker:
    """WhatsApp: истории нет — отдаёт накопленное разом по всем чатам."""
    def __init__(self, rows):
        self.started = self._started = True
        self.rows = rows
        self.calls = 0
    async def fetch_senders(self, group_id="", since_days=30, limit=300):
        self.calls += 1
        out, self.rows = self.rows, []     # воркер обнуляет при чтении
        return out
    async def list_groups(self): return []
    async def stop(self): self.started = self._started = False


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=9100, company_name="ЛидыТест")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_client_bot(s, tid, "111:AAA", "leads_bot")
        a_max = await repo.add_account(s, tid, Platform.max, "+70000009101")
        a_tg  = await repo.add_account(s, tid, Platform.telegram, "+70000009102")
        a_wa  = await repo.add_account(s, tid, Platform.whatsapp, "+70000009103")
        for a in (a_max, a_tg, a_wa):
            await repo.set_account_status(s, a.id, AccountStatus.active)
        max_id, tg_id, wa_id = a_max.id, a_tg.id, a_wa.id
        # Рабочие чаты + один ЧС и один экипаж — их трогать НЕЛЬЗЯ.
        await repo.add_group(s, tid, Platform.max, "m1", "Автокраны МСК", account_id=max_id)
        await repo.add_group(s, tid, Platform.max, "boom", "Чат без доступа", account_id=max_id)
        await repo.add_group(s, tid, Platform.max, "chs1", "ЧС перевозчиков",
                             account_id=max_id, is_blacklist=True)
        await repo.add_group(s, tid, Platform.telegram, "t1", "Самосвалы МО", account_id=tg_id)
        await repo.add_group(s, tid, Platform.telegram, "crew1", "Экипаж машинистов",
                             account_id=tg_id, is_crew=True)
        await repo.add_group(s, tid, Platform.whatsapp, "w1@g.us", "Экскаваторы СПб",
                             account_id=wa_id)

    # Один и тот же человек +7 999 111-22-33 пишет и в Telegram, и в WhatsApp.
    ENGINE._max_workers[max_id] = HistoryWorker({
        "m1": [{"uid": "500", "name": "Пётр Кранов", "msg_count": 4,
                "sample_text": "Ищу автокран 25т", "phone": "", "username": ""}],
        "chs1": [{"uid": "999", "name": "Не должен попасть", "msg_count": 1}],
    })
    ENGINE._tg_workers[tg_id] = HistoryWorker({
        "t1": [{"uid": "500", "name": "Другой человек с тем же id", "msg_count": 2,
                "sample_text": "Нужен самосвал", "phone": "", "username": "samosval"},
               {"uid": "777", "name": "Иван Дублёв", "msg_count": 3,
                "sample_text": "Кто возит песок?", "phone": "+7 999 111-22-33",
                "username": "ivan"}],
        "crew1": [{"uid": "888", "name": "Свой машинист", "msg_count": 5}],
    })
    ENGINE._wa_workers[wa_id] = WaWorker([
        {"uid": "79991112233@s.whatsapp.net", "phone": "79991112233",
         "name": "Иван Д.", "msg_count": 7, "sample_text": "Есть экскаватор?",
         "chat": "w1@g.us", "username": ""},
        {"uid": "79995556677@s.whatsapp.net", "phone": "79995556677",
         "name": "Сергей Ковшов", "msg_count": 2, "sample_text": "Свободен завтра",
         "chat": "w1@g.us", "username": ""},
        {"uid": "79990000000@s.whatsapp.net", "phone": "79990000000",
         "name": "Из чужого чата", "msg_count": 1, "chat": "не-наш-чат@g.us"},
    ])
    # Проверка адаптера на РЕАЛЬНОМ виде данных (боевой лог 10.08): WhatsApp
    # отдаёт в группах приватную адресацию @lid, а не телефон. Первая версия
    # адаптера такие записи отбрасывала — в базу не попало бы большинство людей.
    from app.engine import wa_adapter as _wa

    class _FakeWorkerHTTP:
        async def get(self, path, params):
            return {"senders": {
                "210084533686313@lid": {"count": 4, "name": "Petronas LLC",
                                        "chat": "w1@g.us", "sample": "Автокран 32 т"},
                "79995556677@s.whatsapp.net": {"count": 2, "name": "Сергей",
                                               "chat": "w1@g.us", "sample": "Свободен"},
            }}
    _orig_worker = _wa.WORKER
    _wa.WORKER = _FakeWorkerHTTP()
    _rows = await _wa.WaAccount(999).fetch_senders()
    _wa.WORKER = _orig_worker
    _by = {r["uid"]: r for r in _rows}
    check("@lid-контакт НЕ отброшен (в бою это основной вид адресации)",
          "210084533686313@lid" in _by)
    check("у @lid телефон пустой, а не выдуманный из id",
          _by.get("210084533686313@lid", {}).get("phone") == "")
    check("имя из pushName сохранено",
          _by.get("210084533686313@lid", {}).get("name") == "Petronas LLC")
    check("у классического jid телефон взят",
          _by.get("79995556677@s.whatsapp.net", {}).get("phone") == "79995556677")
    for aid in (max_id, tg_id, wa_id):
        ENGINE._acc_tenant[aid] = tid

    print("── 1. Сбор по всем трём мессенджерам ──")
    st = await ENGINE.import_leads_all(tid, since_days=30)
    async with get_session() as s:
        leads = await repo.list_max_leads(s, tid)
        by_pf = await repo.count_leads_by_platform(s, tid)
    ext = {(l.platform.value, l.external_id) for l in leads}

    check("обошёл все три аккаунта", st["accounts"] == 3)
    check("собраны лиды из MAX", ("max", "500") in ext)
    check("собраны лиды из Telegram", ("telegram", "777") in ext)
    check("собраны лиды из WhatsApp",
          any(p == "whatsapp" for p, _ in ext))
    check("в отчёте есть разбивка по мессенджерам", len(st["by_platform"]) == 3)

    print("\n── 2. Одинаковый id на РАЗНЫХ платформах — разные люди ──")
    check("MAX id=500 и Telegram id=500 записались оба "
          "(старое ограничение уникальности потеряло бы второго)",
          ("max", "500") in ext and ("telegram", "500") in ext)

    print("\n── 3. Один человек в двух мессенджерах — ОДНА строка ──")
    ivan = [l for l in leads if l.phone == "79991112233"]
    check("Иван (Telegram +7 999 111-22-33 и WhatsApp 79991112233) — одна запись",
          len(ivan) == 1)
    check("телефон нормализован", ivan and ivan[0].phone == "79991112233")
    check("счётчик сообщений взят максимальный (7 из WhatsApp, а не 3 из TG)",
          ivan and ivan[0].msg_count == 7)
    check("ник из Telegram сохранён при слиянии", ivan and ivan[0].username == "ivan")

    print("\n── 4. Закрытые чаты не трогаем ──")
    check("из ЧС-чата никто не собран", ("max", "999") not in ext)
    check("из чата экипажа никто не собран", ("telegram", "888") not in ext)
    check("человек из чужого (не нашего) WhatsApp-чата пропущен",
          not any(l.phone == "79990000000" for l in leads))

    print("\n── 5. Недоступный чат — честная ошибка, а не тихий ноль ──")
    check("ошибка чтения чата попала в отчёт", any("доступа" in e for e in st["errors"]))
    check("остальные чаты при этом собраны", st["new"] > 0)

    print("\n── 6. Повторный сбор не плодит дублей ──")
    before = len(leads)
    st2 = await ENGINE.import_leads_all(tid, since_days=30)
    async with get_session() as s:
        leads2 = await repo.list_max_leads(s, tid)
    check("число контактов не выросло", len(leads2) == before)
    check("новых не заявлено", st2["new"] == 0)
    check("WhatsApp во второй раз отдал пусто (воркер обнуляет при чтении)",
          ENGINE._wa_workers[wa_id].calls == 2)

    print("\n── 7. Выгрузка таблицей ──")
    from app.tenant import client_bot as CB

    class FakeUser:
        def __init__(s): s.id = 9100; s.first_name = "В"; s.last_name = ""
    class FakeMsg:
        def __init__(s): s.from_user = FakeUser(); s.message_id = 1; s.answers = []; s.docs = []
        async def answer(s, t, reply_markup=None, **k): s.answers.append((t, reply_markup)); return s
        async def answer_document(s, doc, caption="", **k): s.docs.append((doc, caption)); return s
    class FakeCB:
        def __init__(s, d=""): s.from_user = FakeUser(); s.data = d; s.message = FakeMsg(); s.alerts = []
        async def answer(s, t="", show_alert=False):
            if t: s.alerts.append(t)

    cb = FakeCB("leads_base")
    await CB.leads_base(cb, tid, is_owner=True)
    txt = cb.message.answers[-1][0]
    check("экран базы показывает общее число", str(len(leads2)) in txt)
    check("экран показывает разбивку по мессенджерам",
          "MAX" in txt and "Telegram" in txt and "WhatsApp" in txt)

    cb2 = FakeCB("leads_csv")
    await CB.leads_csv(cb2, tid, is_owner=True)
    check("файл отдан", len(cb2.message.docs) == 1)
    data_x = cb2.message.docs[0][0].data
    rows_x = xlsx_rows(data_x)
    head_x = xlsx_header(data_x)
    check("файл — настоящий Excel (CSV Excel в русской локали ломал в один столбец)",
          cb2.message.docs[0][0].filename.endswith(".xlsx"))
    check("строка на каждый контакт", len(rows_x) == len(leads2))
    check("шапка на месте", head_x[0] == "Мессенджер" and head_x[2] == "Телефон")
    check("телефоны попали в выгрузку", any(r[2] == "+79991112233" for r in rows_x))
    # Проверяем именно НЕПУСТЫЕ: у контактов без номера (в WhatsApp это основная
    # масса — приватная адресация @lid) ячейка пустая, и Excel отдаёт её как None.
    # Важно другое: там, где номер есть, он обязан остаться строкой, иначе Excel
    # покажет 7,9991E+10 вместо телефона.
    phones = [r[2] for r in rows_x if r[2]]
    check(f"телефоны сохранены ТЕКСТОМ ({len(phones)} шт. с номером)",
          phones and all(isinstance(p, str) and p.startswith("+") for p in phones))
    check("у каждой строки все 9 колонок", all(len(r) == 9 for r in rows_x))

    print("\n── 8. Сотруднику база не отдаётся ──")
    cb3 = FakeCB("leads_csv")
    await CB.leads_csv(cb3, tid, is_owner=False)
    check("выгрузка сотруднику запрещена", not cb3.message.docs)

    for aid in (max_id, tg_id, wa_id):
        ENGINE._acc_tenant.pop(aid, None)
    ENGINE._max_workers.pop(max_id, None)
    ENGINE._tg_workers.pop(tg_id, None)
    ENGINE._wa_workers.pop(wa_id, None)
    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
