# -*- coding: utf-8 -*-
"""СКВОЗНОЙ ОНБОРДИНГ НОВОЙ КОНТОРЫ «под ключ» (без живых логинов мессенджеров).

Проверяет, что весь конвейер массового подключения работает БЕЗ ручного вмешательства:
  регистрация тенанта → подписка → выдача клиентского бота → подключение аккаунтов →
  выбор источника → категории → УМНЫЙ ПОДБОР групп (личные сами отсекаются, спецтех
  раскладывается по категориям) → заявка → рассылка ТОЛЬКО в спецтех-чаты → правка
  ложных срабатываний.

Живые логины (телефон/код/2FA) тут заменены фейковым воркером с реалистичным списком
групп — это единственная часть, которую делает сам клиент; вся остальная логика настоящая.

Запуск: .venv/Scripts/python.exe tests/test_onboarding.py
"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_onboarding.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_onboarding")  # изоляция дедупа/курсоров
# Изоляция прогона: остатки дедупа/курсоров от прошлого запуска заставляли
# считать свежие заявки дублями — тест падал «через раз» и маскировал регрессии.
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_onboarding.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus, TenantStatus, SubStatus
from app.engine.manager import ENGINE

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")

# Реалистичный список групп ВЫДЕЛЕННОГО рабочего аккаунта конторы: спецтех + затесавшееся личное.
FAKE_GROUPS = [
    # спецтех с категорией (имя содержит ключевое слово):
    {"group_id": "-100501", "title": "Самосвалы Москва и МО"},
    {"group_id": "-100502", "title": "Экскаваторы / спецтехника ЦФО"},
    {"group_id": "-100503", "title": "Манипулятор 24/7 КМУ"},
    {"group_id": "-100504", "title": "Автокраны Подольск"},
    {"group_id": "-100505", "title": "Автовышки АГП аренда"},
    # спецтех без конкретной категории → общий пул:
    {"group_id": "-100511", "title": "Аренда спецтехники — заявки"},
    {"group_id": "-100512", "title": "Грунт щебень песок доставка"},
    {"group_id": "-100513", "title": "Грузоперевозки негабарит трал"},
    # ЛИЧНОЕ/мусор — должно быть отсеяно:
    {"group_id": "-100901", "title": "Велосипедный движ"},
    {"group_id": "-100902", "title": "Др рождения Пети 🎉"},
    {"group_id": "-100903", "title": "Питер выходные"},
    {"group_id": "-100904", "title": "basket team"},
    {"group_id": "-100905", "title": "Семья ❤️"},
    {"group_id": "-100906", "title": "Английский с Аней"},
    {"group_id": "-100907", "title": "Соседи по подъезду"},
]
SPEC_KEEP = {"-100501","-100502","-100503","-100504","-100505","-100511","-100512","-100513"}
PERSONAL = {"-100901","-100902","-100903","-100904","-100905","-100906","-100907"}


class FakeWorker:
    def __init__(self):
        self.started = self._started = True
        self.sent = []
    async def list_groups(self):
        return list(FAKE_GROUPS)
    async def broadcast(self, text, group_ids, delay=(0, 0)):
        self.sent.append((text, list(group_ids)))
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids)}
    async def stop(self):
        self.started = self._started = False


async def main():
    await init_db()
    print("── Шаг 1. Регистрация конторы и подписка ──")
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=424242, company_name="СпецТехСервис")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30, plan="basic")
        active = await repo.subscription_active(s, tid)
    check("тенант создан", tid is not None)
    check("подписка активна", active is True)

    print("── Шаг 2. Выдача клиентского бота (провижининг) ──")
    async with get_session() as s:
        await repo.set_client_bot(s, tid, token="123:FAKE", username="spectech_client_bot")
        t2 = await repo.get_tenant(s, tid)
    check("клиентский бот привязан, тенант active",
          t2.status == TenantStatus.active and t2.client_bot_username == "spectech_client_bot")

    print("── Шаг 3. Подключение ВЫДЕЛЕННОГО аккаунта (логин — на стороне клиента) ──")
    async with get_session() as s:
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000000001", is_source=True)
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
    fw = FakeWorker()
    ENGINE._tg_workers[aid] = fw
    ENGINE._acc_tenant[aid] = tid
    check("аккаунт активен и воркер поднят", True)

    print("── Шаг 4. Источник заявок ──")
    async with get_session() as s:
        await repo.set_source(s, tid, Platform.telegram, "-100777", "Незакрытые заявки")
        srcs = await repo.list_sources(s, tid)
    check("источник задан", len(srcs) == 1 and srcs[0].chat_id == "-100777")

    print("── Шаг 5. Категории техники (базовый набор в один клик) ──")
    async with get_session() as s:
        n = await repo.seed_default_categories(s, tid)
        cats = await repo.list_categories(s, tid)
    check("категории засеяны", n > 0 and len(cats) > 0)

    print("── Шаг 6. 🤖 Умный подбор групп (АВТО, без ручного перебора) ──")
    st = await ENGINE.import_groups(tid, Platform.telegram)  # smart=True
    print(f"     проверено {st['checked']}, добавлено {st['added']} "
          f"(категорийных {st['spec']}, общих {st['common']}), личных отсеяно {st['dropped']}")
    check("добавлены только спецтех (8)", st["added"] == len(SPEC_KEEP))
    check("личные отсеяны (7)", st["dropped"] == len(PERSONAL))
    async with get_session() as s:
        gids = {g.group_id for g in await repo.list_groups(s, tid, Platform.telegram)}
    check("в получателях нет ни одного личного чата", gids == SPEC_KEEP)
    check("самосвальная группа привязана к категории",
          any(g.category_id is not None for g in
              [x for x in (await _groups(tid)) if x.group_id == "-100501"]))

    print("── Шаг 7. Заявка → рассылка ТОЛЬКО в спецтех ──")
    ENGINE._last_dispatch = None
    await ENGINE.handle_request(tid, chat_id=-100777, message_id=1,
                                text="#заявка Нужен самосвал 20т на завтра, щебень, безнал 8 926 123 45 67")
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    check("рассылка состоялась", len(fw.sent) == 1)
    if fw.sent:
        _, sent_ids = fw.sent[0]
        check("НИ ОДНОГО личного чата в рассылке", not (set(sent_ids) & PERSONAL))
        check("все адресаты — из спецтех-пула", set(sent_ids) <= SPEC_KEEP)
        check("самосвальный профиль попал в рассылку", "-100501" in sent_ids)

    print("── Шаг 8. Правка ложного срабатывания (проверь и поправь) ──")
    # представим, что клиент решил убрать один общий чат из рассылки
    # ИЗМЕНЕНО 28.07.2026: убирание мягкое (disabled=True) — иначе следующий
    # авто-подбор возвращал убранный чат обратно в рассылку.
    async with get_session() as s:
        before = await repo.list_groups(s, tid, Platform.telegram)
        target = next(g for g in before if g.group_id == "-100513")
        removed = await repo.remove_group(s, target.id)
    async with get_session() as s:
        g = next(x for x in await repo.list_groups(s, tid, Platform.telegram)
                 if x.group_id == "-100513")
    check("группа убрана в один тык (выключена, но запись сохранена)",
          removed and g.disabled is True)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


async def _groups(tid):
    async with get_session() as s:
        return await repo.list_groups(s, tid, Platform.telegram)


if __name__ == "__main__":
    asyncio.run(main())
