# -*- coding: utf-8 -*-
"""WA health-check уже поднятых аккаунтов (_wa_health_check).

Баг, который лечит эта проверка: worker.js может уйти в dormant ПОСЛЕ старта
(терминальный обрыв badSession и т.п.) — Python об этом не узнавал, аккаунт
считался живым НАВСЕГДА в self._wa_workers, и рассылка на каждой заявке молча
уходила в /send → «whatsapp offline» → «Доставлено: 0 из N» без единого
объяснения владельцу, что чинить. Проверяем: health-check снимает мёртвый
аккаунт с рассылки, предупреждает владельца РОВНО ОДИН раз (не спамит на
каждой проверке), не трогает аккаунты, которые ещё сами пытаются
переподключиться (dormant=False), не хоронит аккаунт по одному пропущенному
опросу воркера (get вернул None), и снимает пометку «уже предупредили» при
успешном переподключении (wa_finalize).

Запуск: .venv/Scripts/python.exe tests/test_wa_health.py"""
import asyncio, os, sys, pathlib, time
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_wahealth.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_wahealth")
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_wahealth.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus
from app.engine.manager import ENGINE, _WA_STUCK_SEC
from app.engine import wa_adapter

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class FakeStatusWorker:
    """Подменяет wa_adapter.WORKER.get('/status', ...) заготовленным ответом."""
    def __init__(self):
        self.answers: dict[str, dict | None] = {}
        self.calls = 0

    async def get(self, path, params):
        self.calls += 1
        assert path == "/status"
        return self.answers.get(str(params["account_id"]))


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=777, company_name="ЗдоровьеWA")
        tid = t.id
        await repo.activate_subscription(s, t.id, days=30)
        acc = await repo.add_account(s, tid, Platform.whatsapp, "+70000000099")
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id

    dm_messages: list[str] = []
    async def fake_sender(tg_id: int, text: str):
        dm_messages.append(text)
    ENGINE.register_dm(tid, fake_sender)

    fake_worker = FakeStatusWorker()
    orig_get = wa_adapter.WORKER.get
    orig_alive_default = wa_adapter.WORKER._alive
    wa_adapter.WORKER.get = fake_worker.get
    # По умолчанию воркер-ПРОЦЕСС жив (сценарии 1-9 проверяют dormant отдельных
    # аккаунтов, а не смерть всего процесса — это отдельно сценарий 10). Реальный
    # _alive() бьёт по сети на несуществующий в тестах порт и всегда вернул бы
    # False, что увело бы health-check в ветку «процесс мёртв» раньше времени.
    async def fake_alive_default():
        return True
    wa_adapter.WORKER._alive = fake_alive_default

    def reset_engine_state():
        ENGINE._wa_workers[aid] = wa_adapter.WaAccount(aid)
        ENGINE._acc_tenant[aid] = tid
        ENGINE._wa_phone[aid] = "+70000000099"
        ENGINE._wa_dormant.discard(aid)
        ENGINE._clear_wa_notify(aid)   # обе ступени: и «застрял», и «умер»
        ENGINE._wa_disconnected_since.pop(aid, None)
        dm_messages.clear()

    try:
        # 1) воркер не ответил (None) — НЕ хороним аккаунт по одному пропуску
        reset_engine_state()
        fake_worker.answers[str(aid)] = None
        await ENGINE._wa_health_check()
        check("воркер не ответил: аккаунт остался в _wa_workers", aid in ENGINE._wa_workers)
        check("воркер не ответил: предупреждение НЕ ушло", not dm_messages)

        # 2) не подключён, но ЕЩЁ сам пытается (dormant=False) — не мешаем самолечению
        reset_engine_state()
        fake_worker.answers[str(aid)] = {"registered": True, "connected": False,
                                          "dormant": False, "terminal": False}
        await ENGINE._wa_health_check()
        check("транзитный обрыв (dormant=False): аккаунт остался в _wa_workers",
              aid in ENGINE._wa_workers)
        check("транзитный обрыв: предупреждение НЕ ушло", not dm_messages)

        # 2b) 06.08: транзитный обрыв (dormant=False), который тянется дольше
        #     _WA_STUCK_SEC — badSession и т.п. БОЛЬШЕ НЕ капитулирует сам (worker.js),
        #     поэтому health-check обязан предупредить владельца ОДИН раз, НЕ снимая
        #     аккаунт с рассылки (он может ожить сам в любой момент).
        reset_engine_state()
        fake_worker.answers[str(aid)] = {"registered": True, "connected": False,
                                          "dormant": False, "terminal": False}
        await ENGINE._wa_health_check()  # первый тик — просто заводит таймер
        check("застрял (только что): предупреждение ещё НЕ ушло", not dm_messages)
        check("застрял (только что): аккаунт остался в _wa_workers", aid in ENGINE._wa_workers)
        # имитируем «прошло больше порога» без реального ожидания
        ENGINE._wa_disconnected_since[aid] = time.time() - _WA_STUCK_SEC - 5
        await ENGINE._wa_health_check()
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        check("застрял (>порога): предупреждение ушло РОВНО один раз", len(dm_messages) == 1)
        check("застрял (>порога): аккаунт НЕ снят с рассылки (worker.js сам пробует)",
              aid in ENGINE._wa_workers)
        check("застрял: текст называет номер и упоминает, что бот пробует сам",
              "+70000000099" in dm_messages[0] and "продолжает попытки" in dm_messages[0])
        # 07.08: раньше в этом тексте стояло «Бот продолжает пробовать сам» — и он
        # уходил ТАКЖЕ после разлогина (401), когда воркер сознательно НЕ делает ни
        # одной попытки. Клиент цитировал эту фразу как доказательство, что бот
        # долбится в сеть. Теперь ветка 401 отдаёт dormant=true и сюда не попадает,
        # но сам текст всё равно обязан обещать только то, что мы реально делаем.
        check("застрял: бот обещает написать, когда связь вернётся (раньше про "
             "восстановление не сообщали вообще — клиент видел только плохие новости)",
              "когда связь вернётся" in dm_messages[0])
        # ещё один тик мимо порога — БЕЗ повторного спама (кулдаун notify_state)
        await ENGINE._wa_health_check()
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        check("застрял: повторный тик НЕ шлёт второе предупреждение", len(dm_messages) == 1)
        # ожил — таймер и отметка «уже предупредили» снимаются, снова живой
        fake_worker.answers[str(aid)] = {"registered": True, "connected": True,
                                          "dormant": False, "terminal": False}
        await ENGINE._wa_health_check()
        # Восстановление теперь ТОЖЕ шлёт сообщение («снова в сети») — фоновой задачей.
        # Её обязательно надо дождаться здесь, иначе она долетит уже после очистки
        # dm_messages в следующем сценарии и испортит его счёт (гонка, а не дефект).
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        check("застрял → ожил: таймер сброшен", aid not in ENGINE._wa_disconnected_since)
        check("застрял → ожил: клиенту сообщили, что связь вернулась",
              any("снова в сети" in m for m in dm_messages))

        # 3) connected=True — жив, ничего не трогаем
        reset_engine_state()
        fake_worker.answers[str(aid)] = {"registered": True, "connected": True,
                                          "dormant": False, "terminal": False}
        await ENGINE._wa_health_check()
        check("подключён: аккаунт остался в _wa_workers", aid in ENGINE._wa_workers)
        check("подключён: предупреждение НЕ ушло", not dm_messages)

        # 4) ТЕРМИНАЛЬНЫЙ обрыв (badSession) — снимаем с рассылки, предупреждаем РАЗ
        reset_engine_state()
        fake_worker.answers[str(aid)] = {"registered": True, "connected": False,
                                          "dormant": True, "terminal": True}
        await ENGINE._wa_health_check()
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch  # предупреждение уходит через _spawn (фоновая задача)
        check("terminal dormant: снят с _wa_workers", aid not in ENGINE._wa_workers)
        check("terminal dormant: помечен _wa_dormant", aid in ENGINE._wa_dormant)
        check("terminal dormant: ОДНО предупреждение ушло", len(dm_messages) == 1)
        # 09.08: проверяем КОНТРАКТ, а не дословную фразу. Раньше тут стояло
        # `"новая привязка" in ...`, и правка формулировки ломала тест, ничего не
        # говоря о поведении. Содержательное требование к терминальному случаю
        # (WhatsApp реально снял устройство) — прямо позвать на повторную привязку
        # и дать путь: сам такой аккаунт не вернётся никогда.
        check("terminal: текст зовёт привязать заново и даёт путь",
              "привязк" in dm_messages[0] and "Подключить аккаунт" in dm_messages[0])
        check("текст называет номер и путь переподключения",
              "+70000000099" in dm_messages[0] and "Подключить аккаунт" in dm_messages[0])

        # 5) повторный health-check того же мёртвого аккаунта — БЕЗ повторного спама
        #    (аккаунт уже не в _wa_workers, поэтому health-check его даже не смотрит —
        #    но проверяем и явно, что _notify_state не даёт задвоить, если кто-то
        #    вернул бы аккаунт в _wa_workers руками до явного реконнекта)
        ENGINE._wa_workers[aid] = wa_adapter.WaAccount(aid)  # имитируем гонку
        await ENGINE._wa_health_check()
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        check("повторно мёртвый: НЕ слали второе предупреждение", len(dm_messages) == 1)

        # 6) НЕ терминальный, но dormant=True (исчерпан лимит реконнектов) — снимаем,
        #    но формулировка другая («соединение потеряно», не «нужна новая привязка»)
        reset_engine_state()
        fake_worker.answers[str(aid)] = {"registered": True, "connected": False,
                                          "dormant": True, "terminal": False}
        await ENGINE._wa_health_check()
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        check("dormant не-terminal: снят с _wa_workers", aid not in ENGINE._wa_workers)
        # 09.08 — ГЛАВНОЕ РАЗЛИЧИЕ, ради которого эти два текста вообще разные.
        # Здесь отвязки НЕ было, сессия на диске цела. Гнать человека привязываться
        # заново тут ВРЕДНО: каждая лишняя привязка присылает ему системный пуш
        # «связано новое устройство» и сбрасывает налаженную сессию — ровно та
        # лавина уведомлений, на которую жаловался владелец 09.08. Поэтому в
        # нетерминальном тексте не должно быть призыва идти в «Подключить аккаунт»,
        # и он обязан сказать, что отвязки не было.
        check("dormant не-terminal: текст сообщает, что сессия цела и отвязки не было",
              "отвязки не было" in dm_messages[0])
        check("dormant не-terminal: НЕ гонит привязываться заново (иначе лишний пуш)",
              "Подключить аккаунт" not in dm_messages[0])

        # 7) успешное переподключение (wa_finalize) снимает и _wa_dormant, и notify_state
        ENGINE._wa_dormant.add(aid); ENGINE._notify_state[f"wa:{aid}"] = time.time()
        orig_poll = wa_adapter.poll_connected
        async def fake_poll(account_id, timeout=120, interval=3):
            return True
        wa_adapter.poll_connected = fake_poll
        try:
            connected = await ENGINE.wa_finalize(tid, aid, timeout=1)
        finally:
            wa_adapter.poll_connected = orig_poll
        check("wa_finalize вернул True", connected is True)
        check("реконнект снял _wa_dormant", aid not in ENGINE._wa_dormant)
        check("реконнект снял отметку в notify_state (новое предупреждение снова возможно)",
              f"wa:{aid}" not in ENGINE._notify_state)
        check("реконнект вернул аккаунт в _wa_workers", aid in ENGINE._wa_workers)

        # 8) АККАУНТ УЖЕ БЫЛ МЁРТВ ДО ПОДЪЁМА ДВИЖКА (_start_tenant_wa при старте).
        #    Он никогда не попадёт в self._wa_workers, поэтому _wa_health_check его
        #    не увидит — без отдельного уведомления здесь владелец узнавал бы о
        #    мёртвом номере только по «Доставлено: 0 из N» молча на каждой заявке.
        reset_engine_state()
        ENGINE._wa_workers.pop(aid, None)   # старт с нуля — как будто движок только поднялся
        fake_worker.answers[str(aid)] = {"registered": False, "connected": False,
                                          "dormant": True, "terminal": True}
        orig_begin = wa_adapter.begin_login
        async def fake_begin_login(account_id, phone, pair=False, mode="code"):
            return {"registered": False, "connected": False}   # не поднялся
        wa_adapter.begin_login = fake_begin_login
        try:
            n = await ENGINE._start_tenant_wa(tid)
        finally:
            wa_adapter.begin_login = orig_begin
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        check("уже мёртвый при старте: не посчитан поднятым", n == 0)
        check("уже мёртвый при старте: помечен _wa_dormant", aid in ENGINE._wa_dormant)
        check("уже мёртвый при старте: предупреждение ушло", len(dm_messages) == 1)
        check("уже мёртвый при старте: текст зовёт привязать заново и даёт путь",
              "привязк" in dm_messages[0] and "Подключить аккаунт" in dm_messages[0])

        # повторный подъём того же мёртвого номера — БЕЗ повторного спама
        dm_before = len(dm_messages)
        wa_adapter.begin_login = fake_begin_login
        try:
            await ENGINE._start_tenant_wa(tid)
        finally:
            wa_adapter.begin_login = orig_begin
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        check("повторный самолечебный подъём: без повторного предупреждения",
              len(dm_messages) == dm_before)

        # 10) ВЕСЬ Node-процесс воркера умер целиком (крах / ручной kill при деплое —
        #     ровно та ситуация, что случилась вживую при выкатке этого фикса).
        #     self._wa_workers считает аккаунт живым, а спросить не у кого. Health-check
        #     обязан заметить дохлый ПРОЦЕСС (не аккаунт), поднять его заново и
        #     ПЕРЕЗАРЕГИСТРИРОВАТЬ аккаунты — иначе движок долбился бы в /incoming
        #     и /send в пустоту до следующего рестарта ВСЕГО python-процесса.
        reset_engine_state()
        orig_alive = wa_adapter.WORKER._alive
        orig_ensure = wa_adapter.WORKER.ensure
        calls = {"alive": 0, "ensure": 0}
        async def fake_alive():
            calls["alive"] += 1
            return False   # процесс мёртв
        async def fake_ensure():
            calls["ensure"] += 1
            return True    # успешно подняли заново (пустой, без аккаунтов в памяти)
        wa_adapter.WORKER._alive = fake_alive
        wa_adapter.WORKER.ensure = fake_ensure
        revived = {"n": 0}
        orig_begin2 = wa_adapter.begin_login
        async def fake_begin_login_revive(account_id, phone, pair=False, mode="code"):
            revived["n"] += 1
            return {"registered": True, "connected": True}   # процесс поднят — аккаунт ожил
        wa_adapter.begin_login = fake_begin_login_revive
        try:
            await ENGINE._wa_health_check()
        finally:
            wa_adapter.WORKER._alive = orig_alive
            wa_adapter.WORKER.ensure = orig_ensure
            wa_adapter.begin_login = orig_begin2
        check("мёртвый процесс: замечен (_alive вызван)", calls["alive"] == 1)
        check("мёртвый процесс: поднят заново (ensure вызван)", calls["ensure"] == 1)
        check("мёртвый процесс: аккаунт ПЕРЕЗАРЕГИСТРИРОВАН, а не просто помечен dormant",
              revived["n"] == 1)
        check("мёртвый процесс: аккаунт снова в _wa_workers (ожил)", aid in ENGINE._wa_workers)
        check("мёртвый процесс: НЕ повешен в _wa_dormant (ожил, а не сдался)",
              aid not in ENGINE._wa_dormant)

        # ============ 11) ЭСКАЛАЦИЯ «жёлтое → красное» ПРОБИВАЕТ суточный кулдаун ====
        # Разбор 07.08 — корень жалобы клиента. Раньше все три уведомления по WA-аккаунту
        # писали в ОДИН ключ f"wa:{id}" с кулдауном 24ч. Первое же (и в реальном случае
        # ЛОЖНОЕ) жёлтое «не может переподключиться» занимало ключ на сутки и глушило
        # настоящее красное «нужна новая привязка». Живое доказательство было в
        # data/notify_state.json: wa:10 = 06.08 19:57, а обе попытки послать красное
        # (06.08 21:38 и 07.08 11:36) система подавила сама — клиент так и не узнал,
        # что номер отвязан. Теперь ступени независимы.
        reset_engine_state()
        fake_worker.answers[str(aid)] = {"registered": True, "connected": False,
                                          "dormant": False, "terminal": False}
        await ENGINE._wa_health_check()                      # заводим таймер
        ENGINE._wa_disconnected_since[aid] = time.time() - _WA_STUCK_SEC - 5
        await ENGINE._wa_health_check()                      # ушло жёлтое
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        check("эскалация: жёлтое предупреждение ушло", len(dm_messages) == 1)
        # СРАЗУ ЖЕ, в пределах суточного кулдауна, аккаунт умирает по-настоящему
        fake_worker.answers[str(aid)] = {"registered": False, "connected": False,
                                          "dormant": True, "terminal": True}
        await ENGINE._wa_health_check()
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        check("эскалация: красное «привязать заново» ПРОБИЛО кулдаун жёлтого "
             "(до правки клиент этого сообщения не получал вовсе)",
              len(dm_messages) == 2 and "привязк" in dm_messages[1]
              and "Подключить аккаунт" in dm_messages[1])
        check("эскалация: аккаунт снят с рассылки", aid not in ENGINE._wa_workers)

        # ============ 12) ВОССТАНОВЛЕНИЕ: сообщаем и снимаем ОБЕ отметки ============
        # Клиенту раньше приходили только плохие новости — про починку не сообщали
        # никогда. Плюс _clear_notify на ветке «снова подключён» не вызывался вообще,
        # поэтому следующий НАСТОЯЩИЙ сбой в пределах суток проходил молча.
        reset_engine_state()
        fake_worker.answers[str(aid)] = {"registered": True, "connected": False,
                                          "dormant": False, "terminal": False}
        await ENGINE._wa_health_check()
        ENGINE._wa_disconnected_since[aid] = time.time() - _WA_STUCK_SEC - 5
        await ENGINE._wa_health_check()
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        check("восстановление: сперва ушло жёлтое", len(dm_messages) == 1)
        fake_worker.answers[str(aid)] = {"registered": True, "connected": True,
                                          "dormant": False, "terminal": False}
        await ENGINE._wa_health_check()
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        check("восстановление: клиенту сказали, что связь вернулась",
              len(dm_messages) == 2 and "снова в сети" in dm_messages[1])
        check("восстановление: обе отметки сняты — следующий сбой снова предупредит",
              ENGINE._wa_stuck_key(aid) not in ENGINE._notify_state
              and ENGINE._wa_dead_key(aid) not in ENGINE._notify_state)
        # и убеждаемся, что это не разовый эффект: новый сбой в тот же день предупреждает
        fake_worker.answers[str(aid)] = {"registered": True, "connected": False,
                                          "dormant": False, "terminal": False}
        await ENGINE._wa_health_check()
        ENGINE._wa_disconnected_since[aid] = time.time() - _WA_STUCK_SEC - 5
        await ENGINE._wa_health_check()
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        check("восстановление: ПОВТОРНЫЙ сбой в тот же день снова предупредил "
             "(до правки он бы утонул в остатке суточного кулдауна)",
              len(dm_messages) == 3)

        # ============ 13) «Снова в сети» НЕ шлём тем, кого не тревожили ============
        # Иначе каждый штатный обрыв на 10 секунд порождал бы клиенту сообщение —
        # это был бы новый спам вместо вылеченного.
        reset_engine_state()
        fake_worker.answers[str(aid)] = {"registered": True, "connected": True,
                                          "dormant": False, "terminal": False}
        await ENGINE._wa_health_check()
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        check("тишина: аккаунт просто жив и раньше не жаловались — НИЧЕГО не шлём",
              not dm_messages)
    finally:
        wa_adapter.WORKER.get = orig_get
        wa_adapter.WORKER._alive = orig_alive_default
        ENGINE.unregister_dm(tid)
        ENGINE._wa_workers.pop(aid, None)
        ENGINE._acc_tenant.pop(aid, None)
        ENGINE._wa_phone.pop(aid, None)
        ENGINE._wa_dormant.discard(aid)
        ENGINE._clear_wa_notify(aid)   # обе ступени: и «застрял», и «умер»

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
