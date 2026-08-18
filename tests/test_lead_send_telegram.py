# -*- coding: utf-8 -*-
"""РАССЫЛКА ЛИДАМ ПО ДВУМ ПЛАТФОРМАМ (MAX + Telegram).

Просьба владельца 10.08: «нужно сделать рассылку в Telegram». До этого метод
send_dm существовал ТОЛЬКО у MAX-адаптера: 1250 собранных телеграмных контактов
лежали в базе, и написать им было нечем.

Главное, что проверяется:
  • каждый лид получает сообщение ТОЙ платформой, где его нашли;
  • в Telegram пишем по @нику — по числовому id незнакомцу отправить нельзя
    (нужен access_hash, которого у нашего аккаунта нет), такие лиды пропускаем;
  • ограничение НА АККАУНТ (FloodWait/PeerFlood) гасит только свою платформу,
    остальные продолжают работать — иначе один лимит останавливал бы всё.

Запуск: .venv/Scripts/python.exe tests/test_lead_send_telegram.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_tgsend.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_tgsend")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_dbf = ROOT / "data" / "test_tgsend.db"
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


class Sender:
    """Воркер-отправитель: запоминает адресатов, может изобразить лимит аккаунта."""
    def __init__(self, limit_after=None):
        self.started = self._started = True
        self.sent = []
        self.limit_after = limit_after
    async def fetch_senders(self, *a, **kw): return []
    async def list_groups(self): return []
    async def send_dm(self, peer, text):
        if self.limit_after is not None and len(self.sent) >= self.limit_after:
            raise RuntimeError("аккаунт ограничен Telegram (PeerFloodError)")
        self.sent.append(peer)
        return True
    async def stop(self): self.started = self._started = False


async def setup(tenant_name="ТГрассылка", n=1):
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=8800, company_name=tenant_name)
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_client_bot(s, tid, "1:AAA", "tgsend_bot")
        a_max = await repo.add_account(s, tid, Platform.max, f"+7000000{8800+n*2}")
        a_tg = await repo.add_account(s, tid, Platform.telegram, f"+7000000{8801+n*2}")
        for a in (a_max, a_tg):
            await repo.set_account_status(s, a.id, AccountStatus.active)
        await repo.set_lead_outreach_account_id(s, tid, a_max.id)
        await repo.set_lead_sender(s, Platform.telegram, a_tg.id)
        await repo.set_lead_daily_cap(s, tid, 50)
        return tid, a_max.id, a_tg.id


async def main():
    await init_db()
    ENGINE.LEAD_DM_PAUSE = (0, 0)
    tid, max_id, tg_id = await setup()

    async with get_session() as s:
        for i in range(3):
            await repo.upsert_max_lead(s, tid, f"m{i}", f"MAX-клиент {i}", "c", "Автокраны",
                                       "текст", 1, platform=Platform.max)
        for i in range(4):
            await repo.upsert_max_lead(s, tid, f"t{i}", f"TG-клиент {i}", "c", "Самосвалы",
                                       "текст", 1, platform=Platform.telegram,
                                       username=f"user{i}")
        # Без ника — писать нечем: по числовому id незнакомцу Telegram не даст.
        for i in range(2):
            await repo.upsert_max_lead(s, tid, f"noname{i}", f"Без ника {i}", "c", "Тралы",
                                       "текст", 1, platform=Platform.telegram)

    max_w, tg_w = Sender(), Sender()
    ENGINE._max_workers[max_id] = max_w
    ENGINE._tg_workers[tg_id] = tg_w
    ENGINE._acc_tenant[max_id] = tid
    ENGINE._acc_tenant[tg_id] = tid

    print("── 1. Рассылка идёт по обеим платформам ──")
    res = await ENGINE.max_run_lead_pipeline(tid)
    check("ошибок нет", not res.get("error"))
    check("MAX получил своих троих", len(max_w.sent) == 3)
    check("Telegram получил четверых с ником", len(tg_w.sent) == 4)
    check("в Telegram пишем ПО НИКУ, а не по id",
          all(str(p).startswith("@") for p in tg_w.sent))
    check("в MAX пишем по id (там ник не нужен)",
          all(not str(p).startswith("@") for p in max_w.sent))
    check("лиды без ника пропущены, а не потеряны в ошибках",
          res.get("offers_sent") == 7)

    async with get_session() as s:
        left = await repo.list_max_leads(s, tid, only_uncontacted=True)
    check("без ника остались в базе (напишем, когда появится способ)",
          len(left) == 2 and all(not l.username for l in left))
    check("в отчёте есть разбивка по платформам",
          set(res.get("by_platform", {})) == {"max", "telegram"})

    print("\n── 2. Повторный запуск не пишет тем же людям ──")
    before_max, before_tg = len(max_w.sent), len(tg_w.sent)
    await ENGINE.max_run_lead_pipeline(tid)
    check("повторных отправок нет",
          len(max_w.sent) == before_max and len(tg_w.sent) == before_tg)

    print("\n── 3. Лимит Telegram гасит ТОЛЬКО Telegram ──")
    tid2, max2, tg2 = await setup("ЛимитТест", n=2)
    async with get_session() as s:
        for i in range(3):
            await repo.upsert_max_lead(s, tid2, f"mm{i}", f"MAX {i}", "c", "Краны",
                                       "т", 1, platform=Platform.max)
        for i in range(5):
            await repo.upsert_max_lead(s, tid2, f"tt{i}", f"TG {i}", "c", "Краны",
                                       "т", 1, platform=Platform.telegram,
                                       username=f"lim{i}")
    mw, tw = Sender(), Sender(limit_after=2)     # Telegram упрётся после двух
    ENGINE._max_workers[max2] = mw
    ENGINE._tg_workers[tg2] = tw
    ENGINE._acc_tenant[max2] = tid2
    ENGINE._acc_tenant[tg2] = tid2
    res2 = await ENGINE.max_run_lead_pipeline(tid2)
    check("Telegram остановился на лимите", len(tw.sent) == 2)
    check("MAX при этом доставил всех своих", len(mw.sent) == 3)
    check("причина лимита попала в отчёт",
          any("telegram" in e.lower() for e in res2.get("errors", [])))
    async with get_session() as s:
        rest = await repo.list_max_leads(s, tid2, only_uncontacted=True)
    check("недописанные телеграмные остались на следующий раз",
          all(l.platform == Platform.telegram for l in rest) and len(rest) == 3)

    print("\n── 4. Telegram не подключён — MAX всё равно работает ──")
    tid3, max3, tg3 = await setup("БезТелеграма", n=3)
    async with get_session() as s:
        await repo.clear_lead_sender(s, Platform.telegram)
        for i in range(2):
            await repo.upsert_max_lead(s, tid3, f"x{i}", f"MAX {i}", "c", "Краны",
                                       "т", 1, platform=Platform.max)
            await repo.upsert_max_lead(s, tid3, f"y{i}", f"TG {i}", "c", "Краны",
                                       "т", 1, platform=Platform.telegram, username=f"u{i}")
    mw3 = Sender()
    ENGINE._max_workers[max3] = mw3
    ENGINE._acc_tenant[max3] = tid3
    res3 = await ENGINE.max_run_lead_pipeline(tid3)
    check("MAX разослал своим", len(mw3.sent) == 2)
    check("телеграмные не тронуты и не помечены", res3.get("offers_sent") == 2)

    for aid in (max_id, tg_id, max2, tg2, max3):
        ENGINE._max_workers.pop(aid, None)
        ENGINE._tg_workers.pop(aid, None)
        ENGINE._acc_tenant.pop(aid, None)
    await dispose()
    _extra_checks()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)



# ─────────── порядок рассылки и отсев ботов (решения владельца 11.08) ───────────
def _extra_checks():
    """Кому и в каком порядке уходит холодная рассылка.

    1) Сначала САМЫЕ АКТИВНЫЕ авторы. Дневной лимит съедают первые в списке, а
       раньше это были просто свежие контакты: на живой базе первыми стояли люди
       с одним-двумя сообщениями, тогда как активные (187, 141, 115 сообщений)
       ждали своей очереди неделями.
    2) БОТЫ в рассылку не идут. В чатах спецтехники сидят диспетчерские боты и
       пишут больше живых людей — Vovdi2_bot и Vovdi3_bot со 100 сообщениями
       стояли в топе активности и первыми бы и получили оффер.
    """
    from app import repo
    ck = check      # общий счётчик файла, чтобы итог был один на весь прогон

    print("\n── Отсев ботов из рассылки ──")
    for nm in ("Vovdi3_bot", "Vovdi2_bot", "dispatch bot", "АвтоБот"):
        ck(f"«{nm}» опознан как бот", repo.looks_like_bot(nm, "") is True)
    ck("бот по @нику тоже опознан", repo.looks_like_bot("", "zayavki_bot") is True)
    print("── Живых людей не задели ──")
    for nm in ("Алексей", "RUKKI PRO", "АТЛАНТ КОНСАЛТ", "Боташев Иса", "Ботинок", "Нерофгрупп"):
        ck(f"«{nm}» — человек", repo.looks_like_bot(nm, "") is False)
    ck("пустое имя ботом не считается", repo.looks_like_bot("", "") is False)


if __name__ == "__main__":
    asyncio.run(main())
