# -*- coding: utf-8 -*-
"""Лидогенерация из чатов спецтехники MAX (просьба 06.08): пройти по чатам,
куда мы и так рассылаем заявки, и запомнить, КТО в них сам пишет — потенциальный
клиент нашего сервиса рассылки, а не заявка на технику. Импорт ТОЛЬКО читает
историю и сохраняет список в БД — никому ничего не отправляет автоматически.

Проверяем:
  1. MaxAccount.fetch_senders — аггрегирует по автору (не по сообщению), не
     считает СВОИ сообщения, переживает ошибку fetch_history (не падает).
  2. repo.upsert_max_lead — первый раз True (новый), повторно False (уже был),
     обновляет счётчик и пример текста, не путает разные tenant_id.
  3. repo.list_max_leads / mark_lead_contacted.
  4. ENGINE.max_import_leads — сквозной сценарий: несколько чатов, ЧС/экипаж
     пропускаются, ошибка одного чата не рушит остальные, нет живого MAX-
     аккаунта → внятная ошибка, а не исключение.
  5. MaxAccount.send_dm — вычисляет чат ЛОКАЛЬНО (get_chat_id), не падает при
     ошибке отправки (просто False).
  6. ENGINE.max_run_lead_pipeline (просьба 06.08 — авто-оффер лидам): уважает
     тумблер /leads_pause, дневной лимит /leads_cap, паузу между сообщениями,
     не отправляет дважды за день, помечает contacted_at ТОЛЬКО при успехе.
  7. /leads_send_now — ручной запуск ТОГО ЖЕ пайплайна без ожидания 22:00
     (просьба 06.08: «не вижу, чтобы он раскидывал это»), владелец-only,
     повторный вызов в тот же день не дублирует отправку.

Запуск: .venv/Scripts/python.exe tests/test_max_leads.py"""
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
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_maxleads.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_maxleads")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_p = ROOT / "data" / "test_maxleads.db"
if _p.exists():
    _p.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus
from app.engine.manager import ENGINE

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class FakeMsg:
    def __init__(self, time, sender, text):
        self.time = time; self.sender = sender; self.text = text


class FakeClient:
    """Подменяет pymax Client: fetch_history отдаёт заготовленные сообщения
    ПО chat_id, get_cached_user/get_user отдаёт имя по uid."""
    def __init__(self):
        self.history_by_chat: dict = {}
        self.names: dict = {}
        self.raise_for_chat: set = set()
        self.sent_dms: list = []          # [(chat_id, text)]
        self.fail_dm_to: set = set()      # набор chat_id, для которых send_message падает

    async def fetch_history(self, chat_id, backward=300, backward_time=None):
        if chat_id in self.raise_for_chat:
            raise RuntimeError("chat unavailable (кикнули из чата)")
        return self.history_by_chat.get(chat_id, [])

    def get_chat_id(self, first_user_id, second_user_id):
        # реальный pymax считает это локально из пары id; здесь достаточно
        # детерминированной пары для теста
        return int(f"{min(first_user_id, second_user_id)}{max(first_user_id, second_user_id)}")

    async def send_message(self, chat_id, text):
        if chat_id in self.fail_dm_to:
            raise RuntimeError("не удалось отправить (номер заблокировал/чужой чат)")
        self.sent_dms.append((chat_id, text))
        return type("M", (), {"id": 12345})()

    def get_cached_user(self, uid):
        return None

    async def get_user(self, uid):
        class U:
            pass
        u = U()
        name = self.names.get(uid)
        if name is None:
            return None
        u.names = [type("N", (), {"name": name, "first_name": "", "last_name": ""})()]
        return u


class FakeMaxAccount:
    """Достаточно из MaxAccount для fetch_senders: self.client + _is_own +
    describe_user (реальные методы, не мокаем — проверяем их тоже)."""
    def __init__(self, my_id=999):
        self.client = FakeClient()
        self._my_id_val = my_id
        self.account_id = 1  # используется в log.warning внутри fetch_senders

    def _my_id(self):
        return self._my_id_val

    def _is_own(self, sender):
        try:
            return sender is not None and int(sender) == int(self._my_id_val)
        except Exception:
            return False

    async def describe_user(self, uid):
        u = self.client.get_cached_user(int(uid))
        if u is None:
            u = await self.client.get_user(int(uid))
        if u is None:
            return ""
        for n in (u.names or []):
            full = n.name or ""
            if full.strip():
                return full.strip()
        return ""


from app.engine.max_adapter import MaxAccount
FakeMaxAccount.fetch_senders = MaxAccount.fetch_senders
FakeMaxAccount.send_dm = MaxAccount.send_dm


async def main():
    await init_db()

    # ============ 1) fetch_senders: аггрегация, исключение своих, устойчивость к ошибке
    acc = FakeMaxAccount(my_id=999)
    acc.client.history_by_chat[100] = [
        FakeMsg(1000, 111, "Ищу кран 25 тонн"),
        FakeMsg(2000, 111, "Ещё нужен экскаватор"),   # тот же автор — 2-е сообщение
        FakeMsg(3000, 999, "наша рассылка"),           # СВОЁ — не считаем
        FakeMsg(4000, 222, "Сдам самосвал в аренду"),
    ]
    acc.client.names[111] = "Иван Петров"
    acc.client.names[222] = "ООО Техснаб"
    senders = await acc.fetch_senders("100", since_days=30, limit=300)
    by_uid = {s["uid"]: s for s in senders}
    check("нашлось 2 уникальных автора (свои не считаются)", len(senders) == 2)
    check("автор 111: 2 сообщения (аггрегация по автору)", by_uid.get("111", {}).get("msg_count") == 2)
    check("автор 111: пример текста — САМОЕ СВЕЖЕЕ сообщение", by_uid["111"]["sample_text"] == "Ещё нужен экскаватор")
    check("автор 111: имя подтянуто через describe_user", by_uid["111"]["name"] == "Иван Петров")
    check("автор 222: 1 сообщение, имя «ООО Техснаб»",
          by_uid.get("222", {}).get("msg_count") == 1 and by_uid["222"]["name"] == "ООО Техснаб")

    acc.client.raise_for_chat.add(999999)
    raised = False
    try:
        await acc.fetch_senders("999999", since_days=30, limit=300)
    except RuntimeError:
        raised = True
    check("ошибка чтения чата ПРОБРАСЫВАЕТСЯ (не глотается молча — иначе владелец "
         "решит, что в чате реально никто не писал)", raised is True)

    # ============ 2) repo.upsert_max_lead: новый/повторный/апдейт ==================
    async with get_session() as s:
        t1 = await repo.create_tenant(s, owner_tg_id=501, company_name="Лидген-тест")
        t2 = await repo.create_tenant(s, owner_tg_id=502, company_name="Другая контора")
        t1id, t2id = t1.id, t2.id

    async with get_session() as s:
        is_new1 = await repo.upsert_max_lead(s, t1id, "111", "Иван Петров", "100",
                                             "Краны Москва", "Ищу кран", 1)
    check("первый импорт лида — True (новый)", is_new1 is True)

    async with get_session() as s:
        is_new2 = await repo.upsert_max_lead(s, t1id, "111", "Иван Петров", "100",
                                             "Краны Москва", "Ещё нужен экскаватор", 3)
    check("повторный импорт ТОГО ЖЕ лида — False (уже был)", is_new2 is False)
    async with get_session() as s:
        leads = await repo.list_max_leads(s, t1id)
    check("в базе ровно один лид (не задвоился)", len(leads) == 1)
    check("счётчик сообщений обновился (взят максимум)", leads[0].msg_count == 3)
    check("пример текста обновился на свежий", leads[0].sample_text == "Ещё нужен экскаватор")

    # тот же external_id, но ДРУГОЙ tenant — отдельный лид, не путаются
    async with get_session() as s:
        is_new3 = await repo.upsert_max_lead(s, t2id, "111", "Иван Петров", "200",
                                             "Чужой чат", "текст", 1)
    check("тот же MAX-id в ДРУГОМ тенанте — отдельный, новый лид", is_new3 is True)
    async with get_session() as s:
        leads_t1 = await repo.list_max_leads(s, t1id)
        leads_t2 = await repo.list_max_leads(s, t2id)
    check("у t1 всё ещё 1 лид (чужой тенант не подмешался)", len(leads_t1) == 1)
    check("у t2 свой 1 лид", len(leads_t2) == 1)

    # ============ 3) list_max_leads(only_uncontacted) / mark_lead_contacted ========
    async with get_session() as s:
        await repo.upsert_max_lead(s, t1id, "222", "ООО Техснаб", "100",
                                   "Краны Москва", "Сдам самосвал", 1)
    async with get_session() as s:
        all_leads = await repo.list_max_leads(s, t1id)
        uncontacted_before = await repo.list_max_leads(s, t1id, only_uncontacted=True)
    check("всего 2 лида у t1", len(all_leads) == 2)
    check("оба ещё не законтачены", len(uncontacted_before) == 2)

    async with get_session() as s:
        await repo.mark_lead_contacted(s, all_leads[0].id)
    async with get_session() as s:
        uncontacted_after = await repo.list_max_leads(s, t1id, only_uncontacted=True)
    check("после mark_lead_contacted — на одного меньше в НЕконтактированных",
          len(uncontacted_after) == 1)

    # ============ 3b) repo.lead_personal_line — реальная персонализация ============
    # Просьба 06.08: «видел ваши сообщения часто в чате, поэтому вам и предлагаю
    # как активному пользователю» — на РЕАЛЬНЫХ данных лида, не одна фраза всем.
    line_active = repo.lead_personal_line(5, "Краны Москва")
    line_once = repo.lead_personal_line(1, "Краны Москва")
    check("активный автор (msg_count>=3) — упоминает «часто пишете»",
          "часто пишете" in line_active)
    check("разовый автор (msg_count=1) — БЕЗ «часто», мягче формулировка",
          "часто" not in line_once and "Увидел" in line_once)
    check("название чата подставляется в кавычках", "«Краны Москва»" in line_active)
    check("пустое название чата не оставляет кривых пустых кавычек «»",
          "«»" not in repo.lead_personal_line(5, ""))

    # ============ 4) ENGINE.max_import_leads — сквозной сценарий ===================
    async with get_session() as s:
        t3 = await repo.create_tenant(s, owner_tg_id=503, company_name="Сквозной тест")
        t3id = t3.id
        await repo.activate_subscription(s, t3id, days=30)
        acc3 = await repo.add_account(s, t3id, Platform.max, "+70000000333")
        await repo.set_account_status(s, acc3.id, AccountStatus.active)
        aid3 = acc3.id
        await repo.add_group(s, t3id, Platform.max, "-1001", "Краны и экскаваторы")
        await repo.add_group(s, t3id, Platform.max, "-1002", "ЧС перевозчиков", is_blacklist=True)
        await repo.add_group(s, t3id, Platform.max, "-1003", "Экипаж (машинисты)", is_crew=True)
        await repo.add_group(s, t3id, Platform.max, "-1004", "Недоступный чат")

    # нет живого MAX-воркера — внятная ошибка, не исключение
    res_no_worker = await ENGINE.max_import_leads(t3id)
    check("нет живого MAX-аккаунта — вернулась ошибка текстом, не exception",
          "error" in res_no_worker)

    fake_worker = FakeMaxAccount(my_id=999)
    fake_worker.client.history_by_chat[-1001] = [
        FakeMsg(1000, 111, "Ищу кран 25 тонн"),
        FakeMsg(2000, 222, "Сдам самосвал"),
    ]
    fake_worker.client.names[111] = "Иван Петров"
    fake_worker.client.names[222] = "ООО Техснаб"
    # -1002 (ЧС) и -1003 (экипаж) НЕ должны сканироваться вообще
    fake_worker.client.history_by_chat[-1002] = [FakeMsg(1000, 333, "жалоба")]
    fake_worker.client.history_by_chat[-1003] = [FakeMsg(1000, 444, "ищу работу")]
    fake_worker.client.raise_for_chat.add(-1004)  # чат существует, но недоступен (кикнули/нет прав)

    ENGINE._max_workers[aid3] = fake_worker
    ENGINE._acc_tenant[aid3] = t3id
    try:
        res = await ENGINE.max_import_leads(t3id)
        check("отсканировано 1 чат из 2 (ЧС и экипаж пропущены, -1004 упал)",
              res["chats_scanned"] == 1)
        check("всего чатов-кандидатов 2 (без ЧС/экипажа)", res["chats_total"] == 2)
        check("2 новых лида (111 и 222 из -1001)", res["new_leads"] == 2)
        check("одна ошибка зафиксирована текстом (bad_chat), а не уронила весь импорт",
              len(res["errors"]) == 1)

        async with get_session() as s:
            leads3 = await repo.list_max_leads(s, t3id)
        uids3 = {l.external_id for l in leads3}
        check("лид из ЧС-чата (333) НЕ попал в базу", "333" not in uids3)
        check("лид из чата экипажа (444) НЕ попал в базу", "444" not in uids3)
        check("лиды из профильного чата (111, 222) попали", {"111", "222"} <= uids3)

        # повторный импорт — те же лиды, новых 0
        res2 = await ENGINE.max_import_leads(t3id)
        check("повторный импорт: новых лидов 0 (все уже известны)", res2["new_leads"] == 0)
        check("повторный импорт: already_known == 2", res2["already_known"] == 2)

        # ============ 5) send_dm: локальный chat_id, устойчивость к ошибке =====
        ok_dm = await fake_worker.send_dm("111", "текст оффера")
        check("send_dm: успешная отправка — True", ok_dm is True)
        check("send_dm: реально ушло сообщение через send_message",
              any(txt == "текст оффера" for _, txt in fake_worker.client.sent_dms))

        expected_chat_id = fake_worker.client.get_chat_id(999, 111)
        fake_worker.client.fail_dm_to.add(expected_chat_id)
        ok_dm2 = await fake_worker.send_dm("111", "ещё текст")
        check("send_dm: ошибка отправки — False, не исключение", ok_dm2 is False)
        fake_worker.client.fail_dm_to.discard(expected_chat_id)
        fake_worker.client.sent_dms.clear()

        # ============ 6) ENGINE.max_run_lead_pipeline — авто-оффер целиком =====
        # ускоряем паузу между сообщениями (30-90с в бою) — иначе тест шёл бы минуты
        from app.engine import manager as _mgr_mod
        orig_sleep = _mgr_mod.asyncio.sleep
        async def _fast_sleep(_secs):
            await orig_sleep(0)
        _mgr_mod.asyncio.sleep = _fast_sleep
        try:
            async with get_session() as s:
                await repo.set_lead_daily_cap(s, t3id, 1)  # только 1 лид за раз — детерминируем, кому уйдёт
            res_pipe1 = await ENGINE.max_run_lead_pipeline(t3id)
            check("пайплайн: 1 сообщение ушло (лимит=1)", res_pipe1.get("offers_sent") == 1)
            check("пайплайн: батч ровно 1 (соблюдён дневной лимит)", res_pipe1.get("batch_size") == 1)
            check("пайплайн: реально дошло текстом до send_message",
                  len(fake_worker.client.sent_dms) == 1)
            sent_uid_chat, sent_text = fake_worker.client.sent_dms[0]
            check("пайплайн: текст оффера содержит ссылку на бота (плейсхолдер заменён)",
                  "{bot}" not in sent_text)
            check("пайплайн: {personal} тоже подставлен, не остался литералом",
                  "{personal}" not in sent_text)

            async with get_session() as s:
                still_uncontacted = await repo.list_max_leads(s, t3id, only_uncontacted=True)
            check("пайплайн: у отправленного лида проставлен contacted_at "
                 "(несвязанных стало на 1 меньше)", len(still_uncontacted) == 1)

            # повторный запуск В ТОТ ЖЕ ДЕНЬ — дневной лимит (1) уже исчерпан счётчиком
            # реально отправленных, а не флагом-стампом (просьба 06.08 — флаг блокировал
            # повторные ручные попытки НАВСЕГДА, даже если все отправки провалились)
            res_pipe2 = await ENGINE.max_run_lead_pipeline(t3id)
            check("пайплайн: дневной лимит исчерпан счётчиком — skip, а не новая отправка",
                  "skipped" in res_pipe2)
            check("пайплайн: второе сообщение НЕ ушло", len(fake_worker.client.sent_dms) == 1)

            # выключенный тумблер — не отправляет, даже с запасом по лимиту
            async with get_session() as s:
                await repo.set_lead_outreach_enabled(s, t3id, False)
                await repo.set_lead_daily_cap(s, t3id, 5)  # лимит уже НЕ исчерпан — но тумблер важнее
            res_pipe3 = await ENGINE.max_run_lead_pipeline(t3id)
            check("пайплайн: outreach выключен /leads_pause — skip",
                  "skipped" in res_pipe3 and "отключ" in res_pipe3["skipped"])
            check("пайплайн: при выключенном тумблере сообщение НЕ ушло",
                  len(fake_worker.client.sent_dms) == 1)

            # включаем обратно (лимит уже поднят до 5 выше, а sent_today=1 — значит
            # remaining=4, счётчик НЕ надо искусственно сбрасывать, в этом и смысл
            # переделки на подсчёт факта вместо флага). Ошибка отправки НЕ помечает
            # contacted_at. Порядок оставшегося лида заранее не знаем (сортировка по
            # first_seen_at) — смотрим в БД, КОМУ ещё не уходило, и валим отправку именно ему.
            async with get_session() as s:
                await repo.set_lead_outreach_enabled(s, t3id, True)
                remaining_before = await repo.list_max_leads(s, t3id, only_uncontacted=True)
            check("перед 4-м прогоном остался ровно 1 несвязанный лид", len(remaining_before) == 1)
            remaining_uid = remaining_before[0].external_id
            fail_chat_id = fake_worker.client.get_chat_id(999, int(remaining_uid))
            fake_worker.client.fail_dm_to.add(fail_chat_id)
            res_pipe4 = await ENGINE.max_run_lead_pipeline(t3id)
            check("пайплайн: провал отправки учтён отдельно (offers_failed >= 1)",
                  res_pipe4.get("offers_failed", 0) >= 1)
            async with get_session() as s:
                uncontacted_final = {l.external_id for l in
                                     await repo.list_max_leads(s, t3id, only_uncontacted=True)}
            check("пайплайн: лид с провалившейся отправкой НЕ помечен contacted "
                 "(его можно попробовать снова)", remaining_uid in uncontacted_final)

            # ============ 7) /leads_send_now — ручной запуск без ожидания 22:00 =====
            from app.tenant.client_bot import cmd_leads_send_now

            class FakeUser2:
                def __init__(self, uid): self.id = uid

            class FakeMsg2:
                def __init__(self, uid):
                    self.from_user = FakeUser2(uid)
                    self.answers = []
                async def answer(self, text, reply_markup=None, **kw):
                    self.answers.append(text)
                    return FakeMsg2(self.from_user.id)
                async def delete(self):
                    pass

            msg_stranger = FakeMsg2(uid=99999)
            await cmd_leads_send_now(msg_stranger, t3id, is_owner=False)
            # Текст отказа стал общим для всего раздела лидов («его ведёт владелец
            # сервиса»): команды закрыли от клиентов целиком, а не только от
            # не-владельцев кабинета. Проверяем суть — отказ и ни одной отправки.
            check("/leads_send_now: не владелец — отказ, без вызова пайплайна",
                  "владелец" in msg_stranger.answers[-1].lower())
            check("/leads_send_now: не владелец — не создал НИКАКИХ отправок сверх прежнего",
                  len(fake_worker.client.sent_dms) == 1)  # то же 1, что и после res_pipe1

            fake_worker.client.fail_dm_to.discard(fail_chat_id)  # в этот раз реально уйдёт
            msg_owner2 = FakeMsg2(uid=201)
            await cmd_leads_send_now(msg_owner2, t3id, is_owner=True)
            check("/leads_send_now: владелец получил отчёт «Отправлено»",
                  any("Отправлено" in a for a in msg_owner2.answers))
            check("/leads_send_now: сообщение реально ушло воркеру (было 1, стало 2)",
                  len(fake_worker.client.sent_dms) == 2)
            async with get_session() as s:
                none_left = await repo.list_max_leads(s, t3id, only_uncontacted=True)
            check("/leads_send_now: после успешной отправки несвязанных лидов у t3 не осталось",
                  len(none_left) == 0)

            # повторный вызов В ТОТ ЖЕ ДЕНЬ — дневной лимит (5) ещё НЕ исчерпан (отправлено
            # только 2), поэтому в отличие от старой флаговой логики пайплайн честно
            # пытается снова — но несвязанных лидов у t3 уже 0, значит пачка пустая и
            # реальных отправок не будет. Команда должна объяснить ЭТО, а не соврать
            # про «Отправлено: 0 из 0» и не показать ложное «Пропущено» (лимит-то не при чём)
            msg_owner3 = FakeMsg2(uid=201)
            await cmd_leads_send_now(msg_owner3, t3id, is_owner=True)
            check("/leads_send_now: повторный вызов — НЕ ложное «Пропущено» "
                 "(дело не в лимите, лимит ещё не исчерпан)",
                  not any("Пропущено" in a for a in msg_owner3.answers))
            check("/leads_send_now: повторный вызов честно объясняет «лидов сейчас нет», "
                 "а не «Отправлено: 0 из 0»",
                  any("несвязанных лидов сейчас нет" in a for a in msg_owner3.answers))
            check("/leads_send_now: повторный вызов НЕ увеличил число отправленных",
                  len(fake_worker.client.sent_dms) == 2)
        finally:
            _mgr_mod.asyncio.sleep = orig_sleep
    finally:
        ENGINE._max_workers.pop(aid3, None)
        ENGINE._acc_tenant.pop(aid3, None)

    # ============ 8) НЕСКОЛЬКО MAX-аккаунтов у тенанта — выбор ОБЯЗАН быть явным ====
    # Разбор 06.08 («почему рассылка ушла не с моего аккаунта, а с аккаунта
    # менеджера Игоря»): у тенанта 1 в бою подключено ДВА MAX-номера, и старый
    # код брал первый попавшийся живой воркер по порядку словаря в памяти —
    # недетерминированно. Теперь при >1 живом MAX-аккаунте пайплайн ОБЯЗАН либо
    # использовать явно выбранный через /leads_account, либо честно отказать.
    from app.tenant.client_bot import cmd_leads_account, cb_leads_account_pick

    async with get_session() as s:
        t4 = await repo.create_tenant(s, owner_tg_id=504, company_name="Мультименеджер")
        t4id = t4.id
        await repo.activate_subscription(s, t4id, days=30)
        acc_own = await repo.add_account(s, t4id, Platform.max, "+79055535869", manager_tg_id=504)
        acc_mgr = await repo.add_account(s, t4id, Platform.max, "+79990015100", manager_tg_id=777)
        await repo.set_account_status(s, acc_own.id, AccountStatus.active)
        await repo.set_account_status(s, acc_mgr.id, AccountStatus.active)
        aid_own, aid_mgr = acc_own.id, acc_mgr.id
        await repo.add_group(s, t4id, Platform.max, "-2001", "Краны спецтехника")

    worker_own = FakeMaxAccount(my_id=1001)
    worker_own.client.history_by_chat[-2001] = [FakeMsg(1000, 555, "нужен манипулятор")]
    worker_own.client.names[555] = "Клиент А"
    worker_mgr = FakeMaxAccount(my_id=1002)
    worker_mgr.client.history_by_chat[-2001] = [FakeMsg(1000, 555, "нужен манипулятор")]
    worker_mgr.client.names[555] = "Клиент А"

    try:
        # --- 8a. Только ОДИН живой аккаунт — выбирать не из чего, работает как раньше
        ENGINE._max_workers[aid_own] = worker_own
        ENGINE._acc_tenant[aid_own] = t4id
        res_single = await ENGINE.max_import_leads(t4id)
        check("один живой MAX-аккаунт: импорт использует его без вопросов",
              res_single.get("chats_scanned") == 1)

        # --- 8b. Второй живой аккаунт появился — теперь НЕОДНОЗНАЧНО, БЕЗ выбора отказ
        ENGINE._max_workers[aid_mgr] = worker_mgr
        ENGINE._acc_tenant[aid_mgr] = t4id
        res_ambig = await ENGINE.max_import_leads(t4id)
        check("два живых MAX-аккаунта, выбор НЕ сделан: честная ошибка, а не "
              "случайный выбор первого попавшегося", "error" in res_ambig)
        check("ошибка называет ОБА номера, чтобы владелец понял, что выбирать",
              "+79055535869" in res_ambig["error"] and "+79990015100" in res_ambig["error"])
        check("ошибка подсказывает команду для выбора",
              "/leads_account" in res_ambig["error"])
        res_pipe_ambig = await ENGINE.max_run_lead_pipeline(t4id)
        check("та же неоднозначность и в рассылке (max_run_lead_pipeline), не только "
              "в импорте", "error" in res_pipe_ambig)

        # --- 8c. /leads_account: список из двух номеров, кнопки с callback_data
        class FakeUser3:
            def __init__(self, uid): self.id = uid
        class FakeMsg3:
            def __init__(self, uid):
                self.from_user = FakeUser3(uid); self.answers = []
            async def answer(self, text, reply_markup=None, **kw):
                self.answers.append((text, reply_markup)); return FakeMsg3(self.from_user.id)
        class FakeCB3:
            def __init__(self, uid, data):
                self.from_user = FakeUser3(uid); self.data = data
                self.message = FakeMsg3(999999999)
                self.alerts = []
            async def answer(self, text="", show_alert=False):
                if text: self.alerts.append(text)

        def buttons_data(markup):
            out = []
            for row in (getattr(markup, "inline_keyboard", None) or []):
                for b in row:
                    out.append((b.text, b.callback_data))
            return out

        msg_list = FakeMsg3(uid=504)
        await cmd_leads_account(msg_list, t4id, is_owner=True)
        _, markup = msg_list.answers[-1]
        btn_data = buttons_data(markup)
        check("/leads_account: показаны кнопки на ОБА номера",
              len(btn_data) == 2 and {b[0].split()[0] for b in btn_data} == {"+79055535869", "+79990015100"})
        own_cb = next(d for t, d in btn_data if t.startswith("+79055535869"))

        # --- 8d. Не владелец не может выбрать номер (иначе менеджер сам себе бы назначил рассылку)
        cb_stranger = FakeCB3(uid=999, data=own_cb)
        await cb_leads_account_pick(cb_stranger, t4id, is_owner=False)
        async with get_session() as s:
            chosen_after_stranger = await repo.get_lead_outreach_account_id(s, t4id)
        check("посторонний НЕ может назначить аккаунт рассылки", chosen_after_stranger is None)

        # --- 8e. Владелец выбирает свой номер — с этого момента выбор используется
        cb_owner = FakeCB3(uid=504, data=own_cb)
        await cb_leads_account_pick(cb_owner, t4id, is_owner=True)
        async with get_session() as s:
            chosen = await repo.get_lead_outreach_account_id(s, t4id)
        check("владелец выбрал свой номер — сохранилось в настройках", chosen == aid_own)
        check("бот подтвердил выбор именно этого номера",
              any("+79055535869" in a[0] for a in cb_owner.message.answers))

        res_after_choice = await ENGINE.max_import_leads(t4id)
        check("после явного выбора: импорт больше НЕ отказывает, использует "
              "выбранный номер", "error" not in res_after_choice)

        # --- 8f. Рассинхрон кабинета: кнопка была для другого тенанта — не применяем
        cb_wrong_tenant = FakeCB3(uid=504, data=f"leadsacc:{t3id}:{aid_mgr}")
        await cb_leads_account_pick(cb_wrong_tenant, t4id, is_owner=True)
        async with get_session() as s:
            chosen_unchanged = await repo.get_lead_outreach_account_id(s, t4id)
        check("кнопка для чужого кабинета проигнорирована, выбор не сбился",
              chosen_unchanged == aid_own and cb_wrong_tenant.alerts)

        # --- 8g. Выбранный аккаунт отвалился (не живой) — снова честная ошибка,
        # НЕ тихий откат на оставшийся живой (иначе рассылка опять уйдёт не с того номера)
        ENGINE._max_workers.pop(aid_own, None)
        res_after_drop = await ENGINE.max_import_leads(t4id)
        check("выбранный номер отвалился, второй ещё жив: честная ошибка, а НЕ "
              "молчаливый переход на менеджерский", "error" in res_after_drop)
        check("ошибка называет именно выбранный (отвалившийся) номер",
              "+79055535869" in res_after_drop["error"])
    finally:
        ENGINE._max_workers.pop(aid_own, None)
        ENGINE._max_workers.pop(aid_mgr, None)
        ENGINE._acc_tenant.pop(aid_own, None)
        ENGINE._acc_tenant.pop(aid_mgr, None)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
