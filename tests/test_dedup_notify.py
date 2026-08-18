# -*- coding: utf-8 -*-
"""Дедуп как в Арконе: одну заявку не рассылаем повторно 5 мин; осознанный повтор
(>20с) → уведомление в чат-отчётов «повторная, не рассылаю»; двойная доставка
(секунды) → тихо. Запуск: .venv/Scripts/python.exe tests/test_dedup_notify.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_dedupn.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_dedup_notify")  # изоляция дедупа/курсоров
# Изоляция прогона: остатки дедупа/курсоров от прошлого запуска заставляли
# считать свежие заявки дублями — тест падал «через раз» и маскировал регрессии.
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_dedupn.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus
from app.engine.manager import ENGINE, DUP_WINDOW_SEC

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class FakeWorker:
    def __init__(self):
        self.started = self._started = True
        self.sent = []
    async def broadcast(self, text, group_ids, delay=(0, 0)):
        self.sent.append((text, list(group_ids)))
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids)}
    async def stop(self):
        self.started = self._started = False


async def main():
    # окно 5 минут
    check("окно дедупа = 5 минут (300с)", DUP_WINDOW_SEC == 300)

    import time
    from app.engine.manager import DOUBLE_DELIVERY_SEC
    ENGINE._recent_msgs.clear()
    W = DOUBLE_DELIVERY_SEC
    # 1) первый раз — не дубль
    dup, _ = ENGINE._is_duplicate(1, 100, "нужен самосвал завтра",
                                  window_sec=W, source_chat_id="src1")
    check("первая заявка: не дубль", dup is False)
    # 2) ТА ЖЕ, тот же чат-источник, за секунды — двойная доставка → дубль
    dup, _ = ENGINE._is_duplicate(1, 101, "нужен самосвал завтра",
                                  window_sec=W, source_chat_id="src1")
    check("двойная доставка (сек, тот же источник): дубль", dup is True)
    # 3) ТА ЖЕ, но ДРУГОЙ чат-источник (другой менеджер) — НЕ дубль (разойдётся по чатам)
    dup, _ = ENGINE._is_duplicate(1, 102, "нужен самосвал завтра",
                                  window_sec=W, source_chat_id="src2")
    check("та же заявка от ДРУГОГО менеджера — не блокируется целиком", dup is False)
    # 4) состарим метку двойной доставки за окно 25с → повтор уже НЕ двойная доставка
    for k in list(ENGINE._recent_msgs):
        if k[1] == "txt":
            ENGINE._recent_msgs[k] = time.time() - (W + 5)
    dup, _ = ENGINE._is_duplicate(1, 103, "нужен самосвал завтра",
                                  window_sec=W, source_chat_id="src1")
    check("повтор ПОЗЖЕ окна двойной доставки — не дубль (разойдётся по чатам)", dup is False)

    # --- функционально: повтор шлёт уведомление в ОТДЕЛЬНЫЙ чат-отчётов ---
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=5, company_name="Деуп")
        tid = t.id
        await repo.activate_subscription(s, t.id, days=30)  # тест = платящий клиент
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000000005", is_source=True)
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        await repo.add_group(s, tid, Platform.telegram, "g1", "Самосвалы", account_id=aid)
        # отдельный чат-отчётов
        await repo.set_report_chat(s, tid, Platform.telegram, "REPORT", "Отчёты по заявкам")
    fw = FakeWorker()
    ENGINE._tg_workers[aid] = fw; ENGINE._acc_tenant[aid] = tid
    ENGINE._recent_msgs.clear()

    # первая заявка — рассылается + отчёт
    ENGINE._last_dispatch = None
    await ENGINE.handle_request(tid, chat_id=-1, message_id=201, text="#заявка самосвал уникальный текст 111")
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    to_report = [txt for txt, gids in fw.sent if gids == ["REPORT"]]
    to_groups = [txt for txt, gids in fw.sent if gids == ["g1"]]
    check("первая заявка: ушла в группы", bool(to_groups))
    # формулировка изменена 29.07: раньше отчёт врал «разослана» ДО начала отправки.
    # Теперь как в Арконе: сразу «поставлена в рассылку», а по факту — второй отчёт.
    check("отчёт ушёл в ОТДЕЛЬНЫЙ чат-отчётов",
          any("поставлена в рассылку" in t for t in to_report))
    check("итоговый отчёт о ФАКТИЧЕСКОЙ доставке пришёл",
          any("Доставлено:" in t for t in to_report))

    # повтор ТОЙ ЖЕ заявки из ТОГО ЖЕ источника — g1 уже покрыт чат-дедупом →
    # повторно в g1 НЕ шлём (заявка не попадает в один чат дважды).
    fw.sent.clear()
    ENGINE._last_dispatch = None
    await ENGINE.handle_request(tid, chat_id=-1, message_id=203, text="#заявка самосвал уникальный текст 111")
    if ENGINE._last_dispatch:
        await ENGINE._last_dispatch
    await asyncio.sleep(0.05)
    groups_again = [1 for txt, gids in fw.sent if gids == ["g1"]]
    check("повтор: в тот же чат g1 заявка повторно НЕ уходит", not groups_again)

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
