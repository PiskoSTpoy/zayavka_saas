# -*- coding: utf-8 -*-
"""Дымовой тест фундамента (Фаза 0): БД + шифрование + repo.
Запуск:  .venv/Scripts/python.exe tests/test_foundation.py
Использует ВРЕМЕННУЮ БД в data/test_saas.db, чтобы не трогать боевую.
"""
import asyncio, os, sys, pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Изолируем тест: свои ключ и БД ДОЛЖНЫ быть в окружении ДО импорта app.config
# (config читает их один раз при импорте). Ключ генерим напрямую, без app.
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_saas.db'}"

# чистим прошлую тестовую БД
_dbfile = ROOT / "data" / "test_saas.db"
if _dbfile.exists():
    _dbfile.unlink()

from app.db import init_db, get_session, dispose
from app import repo, crypto
from app.models import Platform, AccountStatus, TenantStatus


async def main():
    ok = 0
    fail = 0

    def check(name, cond):
        nonlocal ok, fail
        if cond:
            ok += 1
            print(f"  [OK] {name}")
        else:
            fail += 1
            print(f"  [FAIL] {name}")

    # 1) шифрование
    box = crypto.box()
    secret = "MySecret2FA-Пароль-123"
    enc = box.encrypt(secret)
    check("encrypt меняет текст", enc != secret and len(enc) > 0)
    check("decrypt возвращает исходник", box.decrypt(enc) == secret)

    # 2) БД
    await init_db()
    check("init_db без ошибок", True)

    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=555001, company_name="ООО Ромашка")
        tid = t.id
    check("тенант создан", tid is not None)

    # тот же владелец → тот же тенант
    async with get_session() as s:
        t2 = await repo.get_tenant_by_owner(s, 555001)
    check("поиск тенанта по owner_tg_id", t2 is not None and t2.id == tid)
    check("название конторы сохранено", t2.company_name == "ООО Ромашка")
    check("статус created", t2.status == TenantStatus.created)

    # 3) подписка
    async with get_session() as s:
        active_before = await repo.subscription_active(s, tid)
    check("подписка неактивна до оплаты", active_before is False)

    async with get_session() as s:
        await repo.activate_subscription(s, tid, days=30)
    async with get_session() as s:
        active_after = await repo.subscription_active(s, tid)
    check("подписка активна после активации", active_after is True)

    # 4) клиентский бот (токен шифруется)
    async with get_session() as s:
        await repo.set_client_bot(s, tid, token="123456:AA-fake-token", username="romashka_zayavki_bot")
    async with get_session() as s:
        tok = await repo.get_client_bot_token(s, tid)
        t3 = await repo.get_tenant(s, tid)
    check("токен клиентского бота расшифровывается", tok == "123456:AA-fake-token")
    check("username сохранён", t3.client_bot_username == "romashka_zayavki_bot")
    check("статус тенанта active после создания бота", t3.status == TenantStatus.active)

    # токен в БД лежит зашифрованным (не равен открытому)
    check("токен в БД зашифрован", t3.client_bot_token_enc != "123456:AA-fake-token")

    # 5) аккаунт + секреты
    async with get_session() as s:
        acc = await repo.add_account(s, tid, Platform.telegram, phone="+79990001122", is_source=True)
        aid = acc.id
    async with get_session() as s:
        await repo.set_account_secret(s, aid, session="TELETHON_SESSION_STRING", cloud_password="REDACTED")
    async with get_session() as s:
        sess = await repo.get_account_session(s, aid)
        pw = await repo.get_account_cloud_password(s, aid)
        await repo.set_account_status(s, aid, AccountStatus.active)
    check("session аккаунта расшифровывается", sess == "TELETHON_SESSION_STRING")
    check("облачный пароль расшифровывается", pw == "oblako123")

    # 6) источник, категория, группа
    async with get_session() as s:
        await repo.set_source(s, tid, Platform.max, chat_id="-73134611118804", title="Незакрытые заявки Ромашка")
        cat = await repo.add_category(s, tid, "Манипулятор", ["манипулятор", "кму"])
        await repo.add_group(s, tid, Platform.whatsapp, "120363000@g.us", "Группа1", category_id=cat.id)
        await repo.add_group(s, tid, Platform.whatsapp, "120363111@g.us", "Свободная", is_free_tech=True)
    async with get_session() as s:
        srcs = await repo.list_sources(s, tid)
        cats = await repo.list_categories(s, tid)
        grps = await repo.list_groups(s, tid)
    check("источник сохранён", len(srcs) == 1 and srcs[0].chat_id == "-73134611118804")
    check("категория с ключевыми словами", len(cats) == 1 and "манипулятор" in cats[0].keywords)
    check("группы сохранены", len(grps) == 2)

    # 7) изоляция тенантов: второй тенант не видит данные первого
    async with get_session() as s:
        t_b = await repo.create_tenant(s, owner_tg_id=555002, company_name="ИП Иванов")
        tid_b = t_b.id
    async with get_session() as s:
        grps_b = await repo.list_groups(s, tid_b)
    check("изоляция: у второго тенанта 0 групп", len(grps_b) == 0)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
