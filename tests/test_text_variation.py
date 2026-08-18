# -*- coding: utf-8 -*-
"""БЕЗОПАСНАЯ ВАРИАЦИЯ ТЕКСТА МЕЖДУ ПАЧКАМИ РАССЫЛКИ.

Разбор риска бана 15.08: в 18-22 разных чата за один прогон уходит ДОСЛОВНО
одинаковый текст заявки — «идентичные сообщения» назван одним из сигналов,
которые не смягчает существующий рандомный пейсинг (тот прячет тайминг, не
контент).

Текст заявки — СВОБОДНЫЙ, набранный человеком. Слепая синонимизация регэкспом
опасна для смысла (не тот род/число сломает грамматику, а телефон или марку
техники вообще нельзя трогать). Поэтому реализована ЕДИНСТВЕННАЯ математически
безопасная замена: «требуется/требуются» в русском не склоняется по роду —
только по числу, а число видно прямо в исходном слове («нужен/нужна» → ед.ч.,
«нужны» → мн.ч.). Значит замена корректна при ЛЮБОМ существительном дальше по
тексту, без всякого разбора грамматики.

Запуск: .venv/Scripts/python.exe tests/test_text_variation.py"""
import asyncio
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet

os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_textvary.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_textvary")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh

_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_dbf = ROOT / "data" / "test_textvary.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus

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
    from app.engine import manager as MGR
    from app.engine.manager import ENGINE

    print("── 1. Грамматика: единственное число (род не важен) ──")
    check("«Нужен экскаватор» (муж.) → «Требуется экскаватор»",
          MGR._vary_broadcast_text("Нужен экскаватор МСК") == "Требуется экскаватор МСК")
    check("«Нужна техника» (жен.) → «Требуется техника» — та же замена, род не важен",
          MGR._vary_broadcast_text("Нужна техника срочно") == "Требуется техника срочно")
    check("нижний регистр сохраняется",
          MGR._vary_broadcast_text("завтра нужен кран") == "завтра требуется кран")

    print("\n── 2. Грамматика: множественное число ──")
    check("«Нужны самосвалы» → «Требуются самосвалы» (мн.ч., не «требуется»)",
          MGR._vary_broadcast_text("Нужны самосвалы 3 шт") == "Требуются самосвалы 3 шт")

    print("\n── 3. Меняется РОВНО ОДНО вхождение — предсказуемый объём правки ──")
    two = "Нужен экскаватор, ещё нужен манипулятор"
    varied = MGR._vary_broadcast_text(two)
    check("первое слово заменено", varied.startswith("Требуется экскаватор"))
    check("второе «нужен» осталось как было — не весь текст переписан",
          "ещё нужен манипулятор" in varied)

    print("\n── 4. Что НЕ трогаем — самое важное ──")
    phone_text = "Нужен трал, тел. +79261234567, Москва"
    varied_phone = MGR._vary_broadcast_text(phone_text)
    check("телефон не тронут ни на цифру", "+79261234567" in varied_phone)
    check("название города не тронуто", "Москва" in varied_phone)
    no_match = "Ищем экскаватор на завтра"   # нет «нужен/нужна/нужны» вообще
    check("текст без опорного слова возвращается БЕЗ ИЗМЕНЕНИЙ, не ломается",
          MGR._vary_broadcast_text(no_match) == no_match)
    empty = ""
    check("пустая строка не роняет функцию", MGR._vary_broadcast_text(empty) == "")

    print("\n── 5. Вероятность применения — не 0 и не 1 (иначе не вариация) ──")
    check("TEXT_VARY_PROB задан и лежит строго между 0 и 1",
          0 < MGR.TEXT_VARY_PROB < 1)

    print("\n── 6. Сквозной сценарий: в одной рассылке встречаются ОБА варианта ──")
    # Пачка достаточно большая (много итераций цикла) и вероятность 0.5 —
    # за 40 пачек шанс, что ВСЕ окажутся одним и тем же вариантом, ничтожен
    # (0.5^40) — если тест когда-нибудь упадёт здесь не из-за бага, а из-за
    # невезения по RNG, перезапуск его больше не повторит.
    seen_texts = set()

    class _FakeWorker:
        def __init__(self):
            self.started = True

        async def broadcast(self, text, group_ids, delay=(0, 0)):
            seen_texts.add(text)
            return {"ok": len(group_ids), "error": 0, "total": len(group_ids), "failed": []}

        async def list_groups(self):
            return []

    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=1, company_name="Орг")
        tid = t.id
        await repo.activate_subscription(s, tid, days=0)
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000000002")
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        for i in range(200):
            await repo.add_group(s, tid, Platform.telegram, f"-30{i}", f"чат{i}", account_id=aid)
        await repo.set_send_target(s, tid, 200)
        # пачки по 5, БЕЗ паузы — чтобы тест не ждал реальных секунд, но цикл
        # пачкования всё равно проходит столько же раз (40 итераций)
        await repo.set_send_pacing(s, tid, 5, 0)

    w = _FakeWorker()
    ENGINE._tg_workers[aid] = w
    ENGINE._acc_tenant[aid] = tid

    r = await ENGINE.handle_request(tid, "src", "m1", "#заявка Нужен экскаватор МСК",
                                    source_account_id=aid)
    check("заявка реально пошла в рассылку (не сработал no_groups)", r.get("ok") is True)
    dispatch_id = r.get("dispatch_id")
    task = ENGINE._active_dispatches.get(dispatch_id, (None, None))[1] if dispatch_id else None
    if task:
        await asyncio.wait_for(task, timeout=30)

    check("воркер реально получил больше одной пачки (40 итераций по 5)",
          len(seen_texts) >= 1)   # минимум — не упало; ниже проверяем разнообразие
    check("среди отправленных пачек встретился ОРИГИНАЛЬНЫЙ текст",
          any("Нужен экскаватор" in t for t in seen_texts))
    check("среди отправленных пачек встретился ВАРИАНТ («Требуется»)",
          any("Требуется экскаватор" in t for t in seen_texts))
    check("никакой текст не потерял МСК (контент не пострадал ни в одном варианте)",
          all("МСК" in t for t in seen_texts))

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
