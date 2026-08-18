# -*- coding: utf-8 -*-
"""МАСШТАБ: имитация КРУПНОГО аккаунта (~340 групп) — правильно ли умный подбор
разложит по категориям и разошлёт как Аркона (по категории + общие, ротация,
без личных чатов). Запуск: .venv/Scripts/python.exe tests/test_scale.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_scale.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_scale")  # изоляция дедупа/курсоров
# Изоляция прогона: остатки дедупа/курсоров от прошлого запуска заставляли
# считать свежие заявки дублями — тест падал «через раз» и маскировал регрессии.
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_scale.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus
from app.engine.manager import ENGINE
from app.engine.default_categories import DEFAULT_CATEGORIES

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")

PERSONAL_NAMES = ["Велосипедный движ", "Др рождения", "Питер выходные", "Семья", "Английский клуб",
                  "Соседи по подъезду", "basket team", "Йога утро", "Родительский класс 5Б", "Дачники СНТ"]

# — крупный аккаунт: 20 категорий × 12 групп + 40 общих спец + 60 личных —
GROUPS = []
gid = 1000
PER_CAT = 12
for ci, (cname, kws) in enumerate(DEFAULT_CATEGORIES):
    for j in range(PER_CAT):
        GROUPS.append({"group_id": f"-{gid}", "title": f"{kws[0]} №{j+1} МО"}); gid += 1
COMMON_N = 40
for j in range(COMMON_N):
    GROUPS.append({"group_id": f"-{gid}", "title": f"Аренда спецтехники заявки №{j+1}"}); gid += 1
PERSONAL_N = 60
for j in range(PERSONAL_N):
    GROUPS.append({"group_id": f"-{gid}", "title": f"{PERSONAL_NAMES[j % len(PERSONAL_NAMES)]} {j}"}); gid += 1

SPEC_TOTAL = len(DEFAULT_CATEGORIES) * PER_CAT + COMMON_N  # ожидаемо оставить
PERSONAL_TOTAL = PERSONAL_N


class FakeWorker:
    def __init__(self):
        self.started = self._started = True
        self.sent = []
    async def list_groups(self):
        return list(GROUPS)
    async def broadcast(self, text, group_ids, delay=(0, 0)):
        self.sent.append(list(group_ids))
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids)}
    async def stop(self):
        self.started = self._started = False


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=7, company_name="КрупнаяКонтора")
        tid = t.id
        await repo.activate_subscription(s, t.id, days=30)  # тест = платящий клиент
        await repo.set_smart_routing(s, tid, True)  # этот тест проверяет УМНЫЙ режим (по категориям)
        await repo.seed_default_categories(s, tid)
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000000009", is_source=True)
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
    fw = FakeWorker()
    ENGINE._tg_workers[aid] = fw; ENGINE._acc_tenant[aid] = tid

    print(f"── Крупный аккаунт: {len(GROUPS)} групп (спец {SPEC_TOTAL} + личных {PERSONAL_TOTAL}) ──")
    st = await ENGINE.import_groups(tid, Platform.telegram)
    print(f"   проверено {st['checked']}, добавлено {st['added']} "
          f"(по категориям {st['spec']}, общих {st['common']}), личных отсеяно {st['dropped']}")
    check("ВСЕ личные отсеяны, ни одной в получателях", st["dropped"] == PERSONAL_TOTAL)
    check("добавлены все спец-группы", st["added"] == SPEC_TOTAL)
    check("подавляющее большинство разложено по категориям (>=90%)",
          st["spec"] >= int(len(DEFAULT_CATEGORIES) * PER_CAT * 0.9))

    # распределение по категориям
    async with get_session() as s:
        groups = await repo.list_groups(s, tid, Platform.telegram)
        cats = {c.id: c.name for c in await repo.list_categories(s, tid)}
    from collections import Counter
    bycat = Counter(g.category_id for g in groups)
    filled = sum(1 for cid in cats if bycat.get(cid, 0) >= PER_CAT)
    check(f"категорий заполнено полностью ({filled}/{len(cats)})", filled >= len(cats) - 2)

    # — рассылка заявки: самосвал —
    async def fire(text):
        ENGINE._last_dispatch = None
        await ENGINE.handle_request(tid, chat_id=-1, message_id=hash(text) & 0xffffff, text=text)
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        return fw.sent[-1] if fw.sent else []

    personal_ids = {g.group_id for g in groups if g.category_id is None and "Аренда" not in (g.title or "")}
    # id личных в GROUPS (для контроля, что они вообще НЕ в БД)
    async with get_session() as s:
        db_ids = {g.group_id for g in await repo.list_groups(s, tid)}
    personal_gids = {x["group_id"] for x in GROUPS if any(p in x["title"] for p in PERSONAL_NAMES)}
    check("личные чаты физически отсутствуют в получателях", not (personal_gids & db_ids))

    sent1 = await fire("#заявка Нужен самосвал 20т, щебень, завтра, безнал 89261112233")
    # Контракт изменился 31.07 (просьба заказчика): помимо профильных/общих чатов
    # по лимиту «групп на заявку» (по умолчанию 20) заявка ВСЕГДА уходит ещё и в
    # УНИВЕРСАЛЬНЫЕ чаты («Спецтехника …», «Аренда техники …»), тоже не больше
    # лимита и по ротации. Поэтому потолок теперь ~2×лимит, а не один лимит.
    check("рассылка ушла в разумный объём (не больше 2× лимита)", 15 <= len(sent1) <= 40)
    check("НИ ОДНОГО личного чата в рассылке", not (set(sent1) & personal_gids))
    # профиль самосвала должен присутствовать
    async with get_session() as s:
        samos = [g.group_id for g in await repo.list_groups(s, tid)
                 if g.category_id and cats.get(g.category_id) == "Самосвал"]
    check("в рассылке есть профильные самосвальные группы", bool(set(sent1) & set(samos)))

    # — ротация: 3 заявки подряд охватывают РАЗНЫЕ группы —
    sent2 = await fire("#заявка самосвал песок 10 кубов послезавтра 89261112244")
    sent3 = await fire("#заявка нужен самосвал сыпучка 89261112255")
    union = set(sent1) | set(sent2) | set(sent3)
    check("ротация: 3 заявки охватили больше групп, чем одна", len(union) > len(sent1))
    check("ротация: все адресаты — спец (0 личных за 3 заявки)", not (union & personal_gids))

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
