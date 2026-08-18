# -*- coding: utf-8 -*-
"""ТЕГИ И ПУЛЫ ГРУПП (постановка заказчика от 31.07):

  #заявка    — нужна техника: профильные чаты по типу + ВСЕГДА универсальные
  #свободно  — своя техника простаивает
  #машинист  — нужен человек
  #чс        — жалоба/пробивка: ТОЛЬКО чаты чёрного списка, в чаты техники НИКОГДА

Плюс: «Спецтехника Москва» получает КАЖДУЮ заявку сверх лимита, «ЭП» опознаётся
как экскаватор-погрузчик, и приглашённый по ссылке сотрудник рассылает по СВОИМ чатам.

Запуск: .venv/Scripts/python.exe tests/test_tags_pools.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_tags.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_tags")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
(ROOT / "data").mkdir(exist_ok=True)
_p = ROOT / "data" / "test_tags.db"
if _p.exists():
    _p.unlink()

from app.db import init_db, get_session
from app import repo
from app.engine import routing, group_filter
from app.engine.default_categories import DEFAULT_CATEGORIES
from app.models import Platform, AccountStatus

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
        self.sent += list(group_ids)
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids)}
    async def list_groups(self): return []
    async def stop(self): self.started = self._started = False


def test_tags():
    print("\n--- ТЕГИ ---")
    check("#заявка → Заявка", routing.route("#заявка нужен кран", []).kind == "Заявка")
    check("#свободно → Свободная техника",
          routing.route("#свободно стоит экскаватор", []).kind == "Свободная техника")
    check("#машинист → Машинист",
          routing.route("#машинист нужен на JCB", []).kind == "Машинист")
    check("#чс → ЧС", routing.route("#чс ООО Ромашка не платит", []).kind == "ЧС")
    check("без тега → не заявка", routing.route("просто текст", []) is None)
    # ЧС имеет приоритет: жалоба не должна улететь в чаты техники из-за соседнего тега
    check("#чс + #заявка → всё равно ЧС",
          routing.route("#чс #заявка кидала по крану", []).kind == "ЧС")
    # теги вырезаются из текста рассылки
    check("тег #машинист вырезан из текста",
          "#машинист" not in routing.route("#машинист на кран, 89261112233", []).clean_text)
    check("тег #чс вырезан из текста",
          "#чс" not in routing.route("#чс ООО Ромашка", []).clean_text)


def test_ep():
    print("\n--- «ЭП» = ЭКСКАВАТОР-ПОГРУЗЧИК ---")
    cats = [routing.CatRef(id=i + 1, name=n, keywords=kw)
            for i, (n, kw) in enumerate(DEFAULT_CATEGORIES)]
    got = routing.detect_categories("нужен ЭП на завтра, Одинцово", cats)
    check("«ЭП» распознан как Экскаватор-погрузчик",
          any("Экскаватор-погрузчик" in c.name for c in got))
    # и не ловится внутри других слов
    got2 = routing.detect_categories("нужна эпоксидная смола и депо", cats)
    check("«эп» НЕ ловится в «эпоксидная»/«депо»",
          not any("Экскаватор-погрузчик" in c.name for c in got2))
    got3 = routing.detect_categories("нужен ФП почистить снег", cats)
    check("«ФП» по-прежнему = фронтальный погрузчик",
          any("Фронтальный" in c.name for c in got3))


def test_group_names():
    print("\n--- РАЗБОР НАЗВАНИЙ ГРУПП ---")
    # Универсальность — ДОПОЛНИТЕЛЬНЫЙ признак, а не отдельный вердикт: чат может
    # быть одновременно профильным и «спецтех» («Экскаваторы и спецтехника СПб»),
    # и терять категорию из-за слова «спецтехника» он не должен.
    check("«Спецтехника Москва» → универсальная",
          group_filter.is_universal_name("спецтехника москва"))
    check("«Аренда техники СЗАО» → универсальная",
          group_filter.is_universal_name("аренда техники сзао"))
    check("«Экскаваторы и спецтехника СПб» — И категория, И универсальная",
          group_filter.classify_name(
              "Экскаваторы и спецтехника СПб",
              [routing.CatRef(id=3, name="Экскаватор", keywords=["экскаватор"])]) == 3
          and group_filter.is_universal_name("экскаваторы и спецтехника спб"))
    check("обычный чат НЕ универсальный",
          not group_filter.is_universal_name("экскаваторы мск"))
    check("«ЧС перевозчиков» → чёрный список",
          group_filter.classify_name("ЧС перевозчиков", []) == "blacklist")
    check("«Чёрный список должников» → чёрный список",
          group_filter.classify_name("Чёрный список должников", []) == "blacklist")
    # СТАРАЯ проверка ждала расплывчатый общий добор-пул для непрофильного имени
    # без совпавшей категории клиента. Просьба 04.08 отменила именно это: без
    # явного «Спецтехника»/«любая техника» и без своей категории — только "drop"
    # (владелец разбирает вручную), см. комментарий в group_filter.classify_name.
    check("«Экскаваторы МСК» без своей категории клиента → drop (без расплывчатого добора)",
          group_filter.classify_name("Экскаваторы МСК", []) == "drop")
    check("личная группа по-прежнему отбрасывается",
          group_filter.classify_name("Др Камени", []) == "drop")


def test_select():
    print("\n--- ВЫБОР ГРУПП ---")
    G = routing.GroupRef
    groups = [
        G(id=1, platform="telegram", group_id="prof1", category_id=7),
        G(id=2, platform="telegram", group_id="prof2", category_id=7),
        G(id=3, platform="telegram", group_id="common1", category_id=None),
        G(id=4, platform="telegram", group_id="uni1", category_id=None, is_universal=True),
        G(id=5, platform="telegram", group_id="uni2", category_id=None, is_universal=True),
        G(id=6, platform="telegram", group_id="chs1", category_id=None, is_blacklist=True),
    ]
    sel = routing.select_groups(groups, "telegram", {7}, target=2)
    ids = {g.group_id for g in sel}
    # СТАРЫЕ проверки ждали, что universal-чаты добавляются БОНУСОМ сверх target
    # (было 40 групп вместо настроенных 20 — инцидент, который и привёл к правке).
    # Просьба 04.08: universal — рядовой участник добора «общими», НЕ бонус;
    # target соблюдается строго (routing.py: «...БЕЗ бонуса сверху»). 2 профильных
    # чата уже закрывают target=2 сами — добор до universal тут не доходит.
    check("профильные попали в заявку", "prof1" in ids or "prof2" in ids)
    check("ЧС-чат НЕ получил обычную заявку", "chs1" not in ids)
    check("target соблюдён строго — без бонуса сверху для universal", len(ids) <= 2)

    # добор без совпавшей категории клиента: profile пуст → common (в т.ч.
    # universal) реально участвует в доборе, но тоже НЕ превышает target.
    sel_common = routing.select_groups(groups, "telegram", set(), target=2)
    ids_common = {g.group_id for g in sel_common}
    check("без профильного совпадения добор идёт из common (common1/uni1/uni2)",
          ids_common and ids_common <= {"common1", "uni1", "uni2"})
    check("и здесь target тоже соблюдён строго", len(ids_common) <= 2)

    # ── ИНЦИДЕНТ 01.08: заявка на технику улетела в «Экипаж (машинисты)» ──
    crew_groups = groups + [
        G(id=8, platform="telegram", group_id="crew1", title="Экипаж (машинисты)",
          category_id=None, is_crew=True),
        G(id=9, platform="telegram", group_id="crew2", title="Вакансии на спецтехнику",
          category_id=None, is_crew=True),
    ]
    zay = routing.select_groups(crew_groups, "telegram", {7}, target=3)
    zay_ids = {g.group_id for g in zay}
    check("заявка на технику НЕ идёт в чат экипажа", "crew1" not in zay_ids)
    check("заявка на технику НЕ идёт в чат вакансий", "crew2" not in zay_ids)
    free2 = routing.select_groups(
        crew_groups + [G(id=10, platform="telegram", group_id="free1", is_free_tech=True)],
        "telegram", set(), target=99, is_free=True)
    check("«свободная техника» тоже не идёт в чаты людей",
          not ({"crew1", "crew2"} & {g.group_id for g in free2}))
    mash = routing.select_groups(crew_groups, "telegram", set(), target=3, is_crew_req=True)
    mash_ids = {g.group_id for g in mash}
    check("#машинист идёт в чаты экипажа ГАРАНТИРОВАННО", {"crew1", "crew2"} <= mash_ids)

    chs = routing.select_groups(groups, "telegram", set(), target=99, is_chs=True)
    chs_ids = {g.group_id for g in chs}
    check("#чс ушёл ТОЛЬКО в чёрный список", chs_ids == {"chs1"})

    free = routing.select_groups(
        groups + [G(id=7, platform="telegram", group_id="free1", is_free_tech=True)],
        "telegram", set(), target=99, is_free=True)
    check("#свободно ушёл только в чаты свободной техники",
          {g.group_id for g in free} == {"free1"})


async def test_invited_manager():
    """Сценарий заказчика: пригласили сотрудника по ссылке — он шлёт заявку."""
    print("\n--- ПРИГЛАШЁННЫЙ СОТРУДНИК ШЛЁТ ЗАЯВКУ ---")
    await init_db()
    from app.engine.manager import ENGINE
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=100, company_name="СпецТех")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        # target=3, не 2: у Ильи ровно 2 профильных чата (kran0/kran1) — с target=2
        # они САМИ закрыли бы весь лимит и до universal-добора очередь не дошла бы
        # (просьба 04.08: universal НЕ бонус сверх target). Запас в 1 слот показывает,
        # что universal реально участвует в доборе, когда в target есть место.
        await repo.set_send_target(s, tid, 3)
        await repo.set_smart_routing(s, tid, True)     # маршрутизация по типу техники
        # владелец
        accO = await repo.add_account(s, tid, Platform.telegram, "+70000000001", manager_tg_id=100)
        await repo.set_account_status(s, accO.id, AccountStatus.active)
        O = accO.id
        # ПРИГЛАШЁННЫЙ сотрудник (перешёл по ссылке-приглашению)
        token = await repo.create_team_invite(s, tid, 100)
        tenant_of_token, _ = await repo.use_team_invite(s, token) if hasattr(repo, "use_team_invite") else (tid, None)
        added = await repo.add_member(s, tid, 200, display_name="Илья")
        check("сотрудник добавлен по приглашению", added is True)
        accI = await repo.add_account(s, tid, Platform.telegram, "+70000000002", manager_tg_id=200)
        await repo.set_account_status(s, accI.id, AccountStatus.active)
        I = accI.id
        # категория крана + чаты
        cat = await repo.add_category(s, tid, "Автокран", ["автокран", "кран"])
        for i in range(2):
            await repo.add_group(s, tid, Platform.telegram, f"-Okran{i}", f"краны владельца {i}",
                                 account_id=O, category_id=cat.id)
        for i in range(2):
            await repo.add_group(s, tid, Platform.telegram, f"-Ikran{i}", f"краны Ильи {i}",
                                 account_id=I, category_id=cat.id)
        await repo.add_group(s, tid, Platform.telegram, "-Iuni", "Спецтехника Москва",
                             account_id=I, is_universal=True)
        await repo.add_group(s, tid, Platform.telegram, "-Ichs", "ЧС перевозчиков",
                             account_id=I, is_blacklist=True)

    fwO, fwI = FakeWorker(), FakeWorker()
    ENGINE._tg_workers[O] = fwO; ENGINE._acc_tenant[O] = tid
    ENGINE._tg_workers[I] = fwI; ENGINE._acc_tenant[I] = tid
    said = []
    async def notify(t): said.append(t)

    async def send(uid, text, mid):
        fwO.sent.clear(); fwI.sent.clear(); said.clear()
        ENGINE._recent_msgs.clear(); ENGINE._req_chats.clear(); ENGINE._cursors.clear()
        ENGINE._last_dispatch = None
        r = await ENGINE.handle_request(tid, chat_id=f"bot:{uid}", message_id=str(mid),
                                        text=text, manager_tg_id=uid, notify=notify)
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        return r, set(fwO.sent), set(fwI.sent)

    r, o, i = await send(200, "#заявка автокран 25 тонн на завтра, 89261112233", 1)
    check("заявка сотрудника принята", r and r["ok"])
    check("ушла ТОЛЬКО в чаты сотрудника", o == set() and i)
    check("попала в профильные чаты (краны)", {"-Ikran0", "-Ikran1"} & i)
    check("universal-добор «Спецтехника Москва» попала, раз в target есть место (не бонус, обычный добор)",
          "-Iuni" in i)
    check("НЕ попала в ЧС-чат", "-Ichs" not in i)

    r, o, i = await send(200, "#чс ООО Ромашка не платит второй месяц", 2)
    check("#чс ушёл ТОЛЬКО в ЧС-чат", i == {"-Ichs"} and o == set())

    r, o, i = await send(100, "#заявка автокран 32 тонны, 89261114444", 3)
    check("заявка владельца — только его чаты", o and i == set())
    check("владелец не задел универсальный чат сотрудника", "-Iuni" not in o)


async def test_keyword_sync():
    """«ЭП не добавил»: слово есть в КОДЕ, но у уже созданной категории в БД его нет.
    Правка справочника обязана долетать до существующих контор."""
    print("\n--- СИНХРОНИЗАЦИЯ КЛЮЧЕВЫХ СЛОВ ---")
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=777, company_name="Старая контора")
        # контора, засеянная ДО появления слова «эп»
        await repo.add_category(s, t.id, "Экскаватор-погрузчик", ["экскаватор-погрузчик", "jcb"])
        await repo.add_category(s, t.id, "Мои особые", ["уникальное слово"])
        added = await repo.sync_default_keywords(s, t.id)
        cats = {c.name: [str(k) for k in (c.keywords or [])]
                for c in await repo.list_categories(s, t.id)}
    check("недостающие слова добавлены", bool(added))
    check("«эп» доехало до существующей категории", "эп" in cats.get("Экскаватор-погрузчик", []))
    check("старые слова не потеряны", "jcb" in cats.get("Экскаватор-погрузчик", []))
    check("своя категория клиента не тронута", cats.get("Мои особые") == ["уникальное слово"])
    async with get_session() as s:
        again = await repo.sync_default_keywords(s, t.id)
    check("повторный запуск ничего не меняет (идемпотентно)", not again)


async def main():
    test_tags()
    test_ep()
    test_group_names()
    test_select()
    await test_invited_manager()
    await test_keyword_sync()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
