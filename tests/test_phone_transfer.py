# -*- coding: utf-8 -*-
"""Самообслуживаемый перенос номера между СВОИМИ конторами (просьба 06.08):
если владелец пытается подключить номер, который уже занят в ДРУГОЙ его же
конторе — не отправлять его руками отключать там, а дать кнопку «Отключить
там и подключить здесь» прямо на экране ошибки. КРИТИЧНО: кнопка не должна
появляться (и обработчик должен отказать), если человек НЕ управляет той
другой конторой — иначе любой мог бы силой отключить чужой рабочий номер.

Запуск: .venv/Scripts/python.exe tests/test_phone_transfer.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_phonetransfer.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_phonetransfer")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_p = ROOT / "data" / "test_phonetransfer.db"
if _p.exists():
    _p.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class FakeState:
    def __init__(self): self.st = None; self.data = {}
    async def clear(self): self.st = None
    async def set_state(self, s): self.st = s
    async def get_state(self): return self.st
    async def update_data(self, **kw): self.data.update(kw)
    async def get_data(self): return dict(self.data)


class FakeUser:
    def __init__(self, uid): self.id = uid; self.first_name = "Тест"; self.last_name = ""


class FakeMsg:
    def __init__(self, uid=100, text="", mid=1):
        self.from_user = FakeUser(uid); self.text = text; self.message_id = mid
        self.answers = []
    async def answer(self, text, reply_markup=None, **kw):
        self.answers.append((text, reply_markup)); return FakeMsg(self.from_user.id)
    async def delete(self): pass


class FakeCB:
    def __init__(self, uid=100, data=""):
        self.from_user = FakeUser(uid); self.data = data
        # ВАЖНО: cb.message.from_user в РЕАЛЬНОМ aiogram — это САМ БОТ (сообщение
        # с кнопкой отправил он), НЕ нажавший кнопку человек. Баг 06.08 ровно из-за
        # того, что код где-то читал msg.from_user из cb.message вместо cb.from_user
        # — если тут подставить тот же uid, что и у кликнувшего, тест эту ошибку
        # НЕ поймает (что и произошло с первой версией этого теста).
        self.message = FakeMsg(uid=999999999)   # id «бота», заведомо другой
        self.alerts = []
        self.bot = None
    async def answer(self, text="", show_alert=False):
        if text: self.alerts.append(text)


def buttons(markup):
    out = []
    for row in (getattr(markup, "inline_keyboard", None) or []):
        for b in row:
            out.append(b.text)
    return out


def button_data(markup, label_substr):
    for row in (getattr(markup, "inline_keyboard", None) or []):
        for b in row:
            if label_substr in (b.text or ""):
                return b.callback_data
    return None


async def main():
    await init_db()
    from app.engine.manager import ENGINE
    from app.tenant.client_bot import _do_connect_phone, cb_free_account_and_connect

    # ============ 1) repo.phone_owner_account / can_manage_tenant, база ============
    async with get_session() as s:
        t_own_a = await repo.create_tenant(s, owner_tg_id=201, company_name="Контора владельца А")
        t_own_b = await repo.create_tenant(s, owner_tg_id=201, company_name="Вторая контора того же владельца")
        t_other = await repo.create_tenant(s, owner_tg_id=999, company_name="Чужая контора")
        for t in (t_own_a, t_own_b, t_other):
            await repo.activate_subscription(s, t.id, days=30)
        busy_acc = await repo.add_account(s, t_own_a.id, Platform.telegram, "+79990001234",
                                          manager_tg_id=201)
        await repo.set_account_status(s, busy_acc.id, AccountStatus.active)
        busy_aid = busy_acc.id

    async with get_session() as s:
        found = await repo.phone_owner_account(s, Platform.telegram, "+79990001234",
                                               exclude_tenant_id=t_own_b.id)
        check("phone_owner_account находит занятый номер", found is not None and found.id == busy_aid)
        not_found = await repo.phone_owner_account(s, Platform.telegram, "+79990009999",
                                                    exclude_tenant_id=t_own_b.id)
        check("phone_owner_account: свободный номер — None", not_found is None)

        check("владелец конторы А управляет конторой А", await repo.can_manage_tenant(s, t_own_a.id, 201))
        check("владелец конторы А НЕ управляет чужой конторой", not await repo.can_manage_tenant(s, t_other.id, 201))
        # добавим 201-го участником чужой конторы — теперь может
        await repo.add_member(s, t_other.id, 201, display_name="Гость")
        check("после add_member — уже управляет и чужой конторой", await repo.can_manage_tenant(s, t_other.id, 201))

    # ============ 2) _do_connect_phone: PhoneBusy — кнопка появляется, только если
    #    жмущий управляет ОБЕИМИ конторами ============================================
    st = FakeState()
    await st.update_data(platform=Platform.telegram.value)
    msg_owner = FakeMsg(uid=201)   # тот же владелец — управляет и старой, и новой конторой
    await _do_connect_phone(msg_owner, st, t_own_b.id, "+79990001234")
    last_text, last_markup = msg_owner.answers[-1]
    check("PhoneBusy: тот же владелец видит кнопку переноса",
          any("Отключить там и подключить здесь" in b for b in buttons(last_markup)))
    check("PhoneBusy: текст объясняет, что это его же номер в другой его конторе",
          "другой вашей конторе" in last_text)

    st2 = FakeState()
    await st2.update_data(platform=Platform.telegram.value)
    msg_stranger = FakeMsg(uid=555)   # посторонний человек, не участник конторы А
    await _do_connect_phone(msg_stranger, st2, t_own_b.id, "+79990001234")
    _, stranger_markup = msg_stranger.answers[-1]
    check("PhoneBusy: посторонний НЕ видит кнопку переноса (иначе дыра — угон чужого номера)",
          not any("Отключить там" in b for b in buttons(stranger_markup)))

    # ============ 3) cb_free_account_and_connect: полный перенос ====================
    cb = FakeCB(uid=201, data=f"freeacc:{busy_aid}:{t_own_b.id}")
    await cb_free_account_and_connect(cb, st, t_own_b.id)
    async with get_session() as s:
        old_acc = await repo.list_accounts(s, t_own_a.id, Platform.telegram)
        new_acc = await repo.list_accounts(s, t_own_b.id, Platform.telegram)
    check("после переноса: в СТАРОЙ конторе номера больше нет", len(old_acc) == 0)
    check("после переноса: в НОВОЙ конторе номер появился", len(new_acc) == 1
         and new_acc[0].phone == "+79990001234")
    # БАГ 06.08: manager_tg_id записывался как id БОТА (cb.message.from_user), а
    # не человека, нажавшего кнопку (cb.from_user) — владелец потом видел «у вас
    # не подключён ни один мессенджер», хотя аккаунт реально был подключён.
    check("после переноса: manager_tg_id — это ЧЕЛОВЕК, нажавший кнопку (201), "
         "а НЕ id бота из cb.message", new_acc and new_acc[0].manager_tg_id == 201)
    check("после переноса: бот подтвердил отключение в сообщении",
          any("Отключено там" in a[0] for a in cb.message.answers))

    # ============ 4) защита: чужой callback_data (target_tid не совпадает с текущим) ==
    async with get_session() as s:
        acc2 = await repo.add_account(s, t_own_a.id, Platform.telegram, "+79990005555",
                                      manager_tg_id=201)
        await repo.set_account_status(s, acc2.id, AccountStatus.active)
    cb_wrong_tenant = FakeCB(uid=201, data=f"freeacc:{acc2.id}:{t_own_a.id}")
    # хендлер вызывается как будто мы находимся в кабинете t_own_b, а кнопка была
    # для t_own_a — рассинхрон (открыл несколько кабинетов параллельно)
    await cb_free_account_and_connect(cb_wrong_tenant, FakeState(), t_own_b.id)
    async with get_session() as s:
        still_there = await repo.list_accounts(s, t_own_a.id, Platform.telegram)
    check("рассинхрон кабинета: номер НЕ тронут, показано предупреждение",
          any(a.id == acc2.id for a in still_there) and cb_wrong_tenant.alerts)

    # ============ 5) защита: права отозвали МЕЖДУ показом кнопки и кликом ============
    async with get_session() as s:
        acc3 = await repo.add_account(s, t_own_a.id, Platform.telegram, "+79990007777",
                                      manager_tg_id=201)
        await repo.set_account_status(s, acc3.id, AccountStatus.active)
        await repo.remove_member(s, t_own_a.id, 201)   # владелец покидает контору А (гипотетика)
    # у owner_tg_id самой конторы А всё ещё 201 (create_tenant не менялся) — поэтому
    # can_manage_tenant всё равно True через владение. Проверим на ПОСТОРОННЕМ id,
    # который был участником, а потом его вывели из команды:
    async with get_session() as s:
        await repo.add_member(s, t_own_a.id, 777, display_name="Временный")
    cb_revoked_setup = FakeCB(uid=777, data=f"freeacc:{acc3.id}:{t_own_b.id}")
    async with get_session() as s:
        await repo.remove_member(s, t_own_a.id, 777)   # прав больше нет — прямо перед кликом
    await cb_free_account_and_connect(cb_revoked_setup, FakeState(), t_own_b.id)
    async with get_session() as s:
        still_there3 = await repo.list_accounts(s, t_own_a.id, Platform.telegram)
    check("права отозваны перед кликом — номер НЕ тронут (проверка прямо на клике, не по кэшу)",
          any(a.id == acc3.id for a in still_there3))

    # ============ 6) WhatsApp: перенос ОБЯЗАН по-настоящему отвязать устройство ====
    # Разбор 06.08: раньше тут был stop_account — глушили свой воркер и стирали строку
    # в БД, а привязанное устройство «Google Chrome (Ubuntu)» навсегда оставалось в
    # списке связанных на телефоне. Лимит устройств у WhatsApp (обычно 4) выедался
    # призраками, WhatsApp вышибал ЖИВЫЕ сессии (401), код просил переподвязку, и на
    # каждую переподвязку владельцу летел пуш «Синхронизация ... завершена».
    from app.tenant import client_bot as cb_mod

    unlink_calls = []
    unlink_result = {"ok": True, "logged_out": True}

    async def fake_unlink(account_id):
        unlink_calls.append(account_id)
        return dict(unlink_result)

    connect_calls = []

    async def fake_connect(msg, state, tenant_id_, phone_, manager_id=None):
        connect_calls.append((tenant_id_, phone_, manager_id))

    orig_unlink = ENGINE.unlink_account
    orig_connect = cb_mod._do_connect_phone
    ENGINE.unlink_account = fake_unlink
    cb_mod._do_connect_phone = fake_connect
    try:
        # --- 6a. Устройство успешно снято на стороне WhatsApp ---
        async with get_session() as s:
            wa_acc = await repo.add_account(s, t_own_a.id, Platform.whatsapp,
                                            "+79991112233", manager_tg_id=201)
            await repo.set_account_status(s, wa_acc.id, AccountStatus.active)
            wa_aid = wa_acc.id
        cb_wa = FakeCB(uid=201, data=f"freeacc:{wa_aid}:{t_own_b.id}")
        await cb_free_account_and_connect(cb_wa, FakeState(), t_own_b.id)
        check("WhatsApp-перенос: вызвана НАСТОЯЩАЯ отвязка unlink_account, а не "
              "просто stop_account", unlink_calls == [wa_aid])
        texts_ok = " ".join(a[0] for a in cb_wa.message.answers)
        async with get_session() as s:
            left_in_a = await repo.list_accounts(s, t_own_a.id, Platform.whatsapp)
        check("WhatsApp-перенос: аккаунт удалён из старой конторы",
              not any(a.id == wa_aid for a in left_in_a))
        check("WhatsApp-перенос (успех): бот подтверждает, что устройство снято "
              "и на телефоне", "снято и на телефоне" in texts_ok)
        check("WhatsApp-перенос (успех): лишним предупреждением НЕ пугаем",
              "Связанные устройства" not in texts_ok)
        check("WhatsApp-перенос: после отвязки продолжаем подключение здесь",
              connect_calls and connect_calls[-1][1] == "+79991112233")
        check("WhatsApp-перенос: manager_id — человек (201), а не бот",
              connect_calls and connect_calls[-1][2] == 201)

        # --- 6b. Сокет был мёртв: отвязать на сервере не вышло — ОБЯЗАНЫ предупредить ---
        # Молчать здесь нельзя: именно необнаруженные призраки копятся до лимита и
        # ломают следующую привязку. Пользователь должен узнать сразу.
        unlink_calls.clear()
        unlink_result = {"ok": False, "logged_out": False}
        async with get_session() as s:
            wa_acc2 = await repo.add_account(s, t_own_a.id, Platform.whatsapp,
                                             "+79994445566", manager_tg_id=201)
            await repo.set_account_status(s, wa_acc2.id, AccountStatus.active)
            wa_aid2 = wa_acc2.id
        cb_wa2 = FakeCB(uid=201, data=f"freeacc:{wa_aid2}:{t_own_b.id}")
        await cb_free_account_and_connect(cb_wa2, FakeState(), t_own_b.id)
        texts_bad = " ".join(a[0] for a in cb_wa2.message.answers)
        check("WhatsApp-перенос (отвязка не удалась): отвязку всё равно пытались",
              unlink_calls == [wa_aid2])
        check("WhatsApp-перенос (отвязка не удалась): владельца ПРЕДУПРЕДИЛИ про "
              "ручную чистку «Связанные устройства»", "Связанные устройства" in texts_bad)
        check("WhatsApp-перенос (отвязка не удалась): НЕ врём, что устройство снято",
              "снято и на телефоне" not in texts_bad)
        check("WhatsApp-перенос (отвязка не удалась): подключение здесь всё равно "
              "продолжено — перенос не должен вставать колом",
              connect_calls and connect_calls[-1][1] == "+79994445566")

        # --- 6c. Telegram: никакой отвязки WhatsApp быть не должно ---
        unlink_calls.clear()
        async with get_session() as s:
            tg_acc = await repo.add_account(s, t_own_a.id, Platform.telegram,
                                            "+79996667788", manager_tg_id=201)
            await repo.set_account_status(s, tg_acc.id, AccountStatus.active)
            tg_aid = tg_acc.id
        cb_tg = FakeCB(uid=201, data=f"freeacc:{tg_aid}:{t_own_b.id}")
        await cb_free_account_and_connect(cb_tg, FakeState(), t_own_b.id)
        texts_tg = " ".join(a[0] for a in cb_tg.message.answers)
        check("Telegram-перенос: unlink_account вызван (внутри сам решит, что для "
              "не-WhatsApp отвязывать нечего)", unlink_calls == [tg_aid])
        check("Telegram-перенос: про «Связанные устройства» WhatsApp не пишем",
              "Связанные устройства" not in texts_tg)
    finally:
        ENGINE.unlink_account = orig_unlink
        cb_mod._do_connect_phone = orig_connect

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
