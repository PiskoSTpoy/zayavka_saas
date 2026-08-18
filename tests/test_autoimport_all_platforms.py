# -*- coding: utf-8 -*-
"""ДОГОН СПИСКА ГРУПП И ЧЕСТНОЕ УВЕДОМЛЕНИЕ «ГОТОВО» — НА ВСЕХ ТРЁХ ПЛАТФОРМАХ.

Разбор 15.08. Владелец прислал скриншот: сразу после привязки Telegram-аккаунта
бот написал «Группы уже подтягиваются и раскладываются по категориям», а первая
же тестовая заявка тут же отчиталась «Заявка принята, но подходящих чатов не
нашлось». Причина в коде: расширенный повторный догон списка групп после
подключения (asyncio-цикл с паузами) стоял ТОЛЬКО у WhatsApp — Telegram и MAX
получали ровно ОДНУ попытку `import_groups` и не пересобирали список, даже если
API отдало неполные данные сразу после логина (гонка старта воркера/прогрева
dialog-листа).

Теперь у ВСЕХ трёх платформ есть повторный догон (свой темп на платформу), и по
завершении — отдельное честное сообщение владельцу «✅ готово» вместо того,
чтобы «уже подтягиваются» звучало как готовый факт в момент, когда список ещё
не собран.

Запуск: .venv/Scripts/python.exe tests/test_autoimport_all_platforms.py"""
import asyncio
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_autoimportall.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_autoimportall")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_dbf = ROOT / "data" / "test_autoimportall.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform

ok = fail = 0


def check(name, cond):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [OK] {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")


async def main():
    await init_db()
    from app.engine.manager import ENGINE

    OWNER = 601
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=OWNER, company_name="Орг")
        tid = t.id

    dm_sent: list = []

    async def fake_dm(tenant_id, text):
        dm_sent.append(text)
        return True

    ENGINE._dm_owner = fake_dm

    print("── 1. Повторный догон идёт у ВСЕХ платформ, не только у WhatsApp ──")
    for platform in (Platform.telegram, Platform.max, Platform.whatsapp):
        calls = {"n": 0}

        async def fake_import(tenant_id, pf, _calls=calls):
            _calls["n"] += 1
            # первый вызов — «пусто» (имитация гонки старта), второй — нашлись группы,
            # третий+ — стабильно пусто (imitates "список пришёл, новых нет")
            if _calls["n"] == 1:
                return {"added": 0, "spec": 0, "common": 0, "dropped": 0, "checked": 0}
            if _calls["n"] == 2:
                return {"added": 3, "spec": 2, "common": 1, "dropped": 0, "checked": 5}
            return {"added": 0, "spec": 0, "common": 0, "dropped": 0, "checked": 50}

        async def fake_recheck(tenant_id, pf=None):
            return []

        real_sleep = asyncio.sleep
        sleep_calls = {"n": 0}

        async def fast_sleep(_sec, _real=real_sleep):
            sleep_calls["n"] += 1
            await _real(0)   # мгновенно, но реально отдаёт управление циклу событий

        ENGINE.import_groups = fake_import
        ENGINE.recheck_groups = fake_recheck
        dm_sent.clear()
        orig_sleep = asyncio.sleep
        asyncio.sleep = fast_sleep
        try:
            await ENGINE.auto_import_on_connect(tid, platform, account_id=999, fresh=True)
        finally:
            asyncio.sleep = orig_sleep

        check(f"{platform.value}: import_groups вызван больше одного раза (реальный догон)",
              calls["n"] > 1)
        check(f"{platform.value}: цикл догона реально ждал между попытками (не просто цикл без сна)",
              sleep_calls["n"] > 0)

    print("\n── 2. Уведомление «готово» с реальными цифрами ──")
    async with get_session() as s:
        cat = await repo.add_category(s, tid, "Экскаватор", ["экскаватор"])
        await repo.add_group(s, tid, Platform.telegram, "-501", "Экскаваторы МСК",
                             account_id=42, category_id=cat.id)
        await repo.add_group(s, tid, Platform.telegram, "-502", "Общая спецтехника",
                             account_id=42)
        # чужой аккаунт — не должен попасть в подсчёт
        await repo.add_group(s, tid, Platform.telegram, "-503", "Чужой аккаунт",
                             account_id=43)
    dm_sent.clear()
    await ENGINE._notify_groups_ready(tid, Platform.telegram, account_id=42)
    check("сообщение о готовности отправлено", len(dm_sent) == 1)
    text = dm_sent[0] if dm_sent else ""
    check("посчитаны только группы ЭТОГО аккаунта (2, не 3)", "2 всего" in text)
    check("профильная/общая разбивка верна (1 проф., 1 общ.)",
          "1 профильных" in text and "1 общих" in text)
    check("формулировка — «готово», а не «подтягиваются»", "разложены" in text)
    check("сказано прямо: можно рассылать", "можно рассылать" in text.lower())

    print("\n── 3. Честный ответ, если группы не нашлись вообще ──")
    dm_sent.clear()
    await ENGINE._notify_groups_ready(tid, Platform.max, account_id=999999, fresh=True)
    check("сообщение всё равно ушло (не тишина)", len(dm_sent) == 1)
    text2 = dm_sent[0] if dm_sent else ""
    check("честно сказано, что не нашлось", "не нашлось" in text2)
    check("подсказана кнопка для ручной проверки", "Проверить и поправить" in text2)

    print("\n── 3b. …но на РЯДОВОМ рестарте про пустой аккаунт молчим ──")
    # Иначе аккаунт с нулём групп слал бы это владельцу после КАЖДОГО
    # перезапуска процесса, а их бывает по несколько за день.
    dm_sent.clear()
    await ENGINE._notify_groups_ready(tid, Platform.max, account_id=999999, fresh=False)
    check("на рестарте (fresh=False) пустой аккаунт молчит", dm_sent == [])
    # А вот если группы ЕСТЬ — сообщение уходит в любом случае: оно всё равно
    # придёт ровно один раз (дальше сработает ранний выход «уже собрано»).
    dm_sent.clear()
    await ENGINE._notify_groups_ready(tid, Platform.telegram, account_id=42, fresh=False)
    check("а найденные группы подтверждаются даже без fresh", len(dm_sent) == 1)

    print("\n── 4. Сообщения при подключении больше не выдают процесс за готовый факт ──")
    src = (ROOT / "app" / "tenant" / "client_bot.py").read_text(encoding="utf-8")
    check("Telegram: сказано, что рассылка ПОКА НЕ идёт",
          "Рассылка с него пока НЕ идёт" in src)
    check("нет больше формулировки «уже подтягиваются» как свершившегося факта",
          "уже подтягиваются и раскладываются" not in src)

    print("\n── 5. Аккаунт с нулём групп: heartbeat-рестарт НЕ гоняет догон повторно ──")
    # Без этого гарда каждый цикл self-heal (раз в 5 мин, реально) заново запускал
    # бы весь повтор (до 2 мин у Telegram/MAX, до 27 у WhatsApp) и слал бы «не
    # нашлось» по кругу для аккаунта, у которого групп нет и не будет.
    calls5 = {"n": 0}

    async def fake_import5(tenant_id, pf):
        calls5["n"] += 1
        return {"added": 0, "spec": 0, "common": 0, "dropped": 0, "checked": 0}

    async def fake_recheck5(tenant_id, pf=None):
        return []

    real_sleep = asyncio.sleep

    async def instant_sleep(_sec, _real=real_sleep):
        await _real(0)

    ENGINE.import_groups = fake_import5
    ENGINE.recheck_groups = fake_recheck5
    dm_sent.clear()
    orig_sleep = asyncio.sleep
    asyncio.sleep = instant_sleep
    try:
        # первый прогон на РЕСТАРТЕ (fresh=False) — работу делает, но молчит:
        # человек ничего не подключал, сообщать не о чем (см. секцию 3b).
        await ENGINE.auto_import_on_connect(tid, Platform.max, account_id=777, fresh=False)
        first_calls = calls5["n"]
        check("первый прогон реально вызывал import_groups", first_calls > 1)
        check("но владельцу НЕ писал — это рестарт, а не подключение", dm_sent == [])

        # ВТОРОЙ прогон — как будто heartbeat_loop перезапустил канал 5 минут спустя
        await ENGINE.auto_import_on_connect(tid, Platform.max, account_id=777, fresh=False)
        check("повторный (не fresh) прогон НЕ дёргает import_groups снова",
              calls5["n"] == first_calls)
        check("и по-прежнему молчит", dm_sent == [])

        # А вот явный fresh=True (человек сам переподключился) обходит гард —
        # и обязан честно отчитаться, даже если групп не нашлось.
        await ENGINE.auto_import_on_connect(tid, Platform.max, account_id=777, fresh=True)
        check("явный fresh=True обходит гард — import_groups вызван снова",
              calls5["n"] > first_calls)
        check("и на подключение владелец ответ получил", len(dm_sent) == 1)

        # Пометка от кабинета (mark_fresh_login) действует как настоящий fresh —
        # это путь Telegram: его логин зовёт auto_import через start_tenant.
        calls_before = calls5["n"]
        dm_sent.clear()
        ENGINE.mark_fresh_login(778)
        await ENGINE.auto_import_on_connect(tid, Platform.max, account_id=778, fresh=False)
        check("mark_fresh_login приравнивается к настоящему подключению",
              calls5["n"] > calls_before and len(dm_sent) == 1)
        # …и срабатывает РОВНО ОДИН раз — пометка потребляется
        dm_sent.clear()
        calls_before2 = calls5["n"]
        await ENGINE.auto_import_on_connect(tid, Platform.max, account_id=778, fresh=False)
        check("пометка одноразовая — второй раз уже обычный рестарт",
              calls5["n"] == calls_before2 and dm_sent == [])
    finally:
        asyncio.sleep = orig_sleep

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
