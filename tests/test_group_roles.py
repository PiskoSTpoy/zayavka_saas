# -*- coding: utf-8 -*-
"""РУЧНАЯ РАЗМЕТКА ПОЛУЧАТЕЛЕЙ («Кому что слать»).

Просьба владельца 10.08: «добавь кнопку исключения групп, в которые шлёт по
категориям — может по поиску машинистов слать в рабочую группу машинистов наших».
Флаги is_crew/is_blacklist/is_free_tech в движке были, но интерфейса к ним не
существовало вовсе: чат опознавался ТОЛЬКО по названию. Название внутреннего чата
бывает любым («Наши», «Бригада 2»), поэтому нужна ручная пометка.

ГЛАВНОЕ, что здесь проверяется: ручной выбор ПЕРЕЖИВАЕТ суточную перепроверку.
Без флага role_locked строка `g.is_blacklist = g.is_crew = g.is_free_tech = False`
в recheck_groups на следующий же день сбрасывала бы решение человека, и заявки
на технику снова полетели бы во внутренний чат машинистов.

Запуск: .venv/Scripts/python.exe tests/test_group_roles.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_roles.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_roles")
import shutil as _shutil
_shutil.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_roles.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session, dispose
from app import repo
from app.models import Platform, AccountStatus, DestGroup
from app.engine.manager import ENGINE
from app.engine.routing import GroupRef, select_groups

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


async def main():
    await init_db()
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=771, company_name="РолиТест")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        acc = await repo.add_account(s, tid, Platform.telegram, "+70000000771")
        await repo.set_account_status(s, acc.id, AccountStatus.active)
        aid = acc.id
        cat = await repo.add_category(s, tid, "Экскаватор", ["экскаватор"])
        cat_id = cat.id

        # ЧУЖОЙ тенант — для проверки защиты от подделки id в callback_data.
        other = await repo.create_tenant(s, owner_tg_id=772, company_name="Чужая контора")
        other_id = other.id

        # A. Внутренний чат машинистов с НЕВИННЫМ названием: авто-фильтр по имени
        #    опознать его не может — ровно тот случай, ради которого делалась кнопка.
        gA = await repo.add_group(s, tid, Platform.telegram, "gA", "Бригада 2", account_id=aid)
        idA = gA.id
        # B. Явно технический чат — останется обычным.
        gB = await repo.add_group(s, tid, Platform.telegram, "gB", "Экскаваторы Москва",
                                  account_id=aid, category_id=cat_id)
        idB = gB.id
        # C. Чат, который АВТО-фильтр считает экипажем по названию, но владелец
        #    решил, что это обычный рабочий чат — обратное направление правки.
        gC = await repo.add_group(s, tid, Platform.telegram, "gC", "Экипаж машинистов",
                                  account_id=aid, is_crew=True)
        idC = gC.id
        # D. Отключённая группа — назначение роли обязано вернуть её в строй.
        gD = await repo.add_group(s, tid, Platform.telegram, "gD", "Спецтехника СПб", account_id=aid)
        idD = gD.id
        await repo.remove_group(s, idD, tenant_id=tid)

    # ---------------- 1. Установка роли ----------------
    print("\n── 1. Ручная установка роли ──")
    async with get_session() as s:
        r = await repo.set_group_role(s, idA, "crew", tenant_id=tid)
        check("set_group_role('crew') вернул True", r is True)
    async with get_session() as s:
        g = await s.get(DestGroup, idA)
        check("is_crew выставлен", g.is_crew is True)
        check("is_blacklist/is_free_tech сброшены", not g.is_blacklist and not g.is_free_tech)
        check("role_locked=True (авто-фильтр больше не судья)", g.role_locked is True)
        check("group_role() читает роль обратно", repo.group_role(g) == "crew")

    async with get_session() as s:
        await repo.set_group_role(s, idC, "normal", tenant_id=tid)
    async with get_session() as s:
        g = await s.get(DestGroup, idC)
        check("обратная правка: 'Экипаж машинистов' → обычный чат", g.is_crew is False)
        check("роль обычного чата тоже фиксируется", g.role_locked is True)

    # ---------------- 2. Живучесть при суточной перепроверке ----------------
    print("\n── 2. Ручной выбор переживает суточную перепроверку ──")
    await ENGINE.recheck_groups(tid)
    async with get_session() as s:
        gA_ = await s.get(DestGroup, idA)
        gC_ = await s.get(DestGroup, idC)
        gB_ = await s.get(DestGroup, idB)
    check("«Бригада 2» ОСТАЛАСЬ экипажем после recheck_groups "
          "(без role_locked фильтр по имени сбросил бы её в обычную)", gA_.is_crew is True)
    check("«Бригада 2» не отключена перепроверкой", gA_.disabled is False)
    check("«Экипаж машинистов» ОСТАЛСЯ обычным, хотя имя кричит про экипаж",
          gC_.is_crew is False)
    check("неразмеченный технический чат перепроверку проходит как раньше",
          gB_.disabled is False and gB_.is_crew is False)

    # Повторный прогон — идемпотентность (суточный цикл ходит каждый день).
    await ENGINE.recheck_groups(tid)
    async with get_session() as s:
        gA_ = await s.get(DestGroup, idA)
    check("вторая перепроверка тоже не трогает ручную роль", gA_.is_crew is True)

    # ---------------- 3. Универсальный ----------------
    print("\n── 3. Переключатель «универсальный» ──")
    async with get_session() as s:
        on = await repo.toggle_group_universal(s, idB, tenant_id=tid)
        check("обычный чат можно сделать универсальным", on is True)
    async with get_session() as s:
        off = await repo.toggle_group_universal(s, idB, tenant_id=tid)
        check("повторное нажатие выключает", off is False)
    async with get_session() as s:
        refused = await repo.toggle_group_universal(s, idA, tenant_id=tid)
        check("чат экипажа универсальным сделать НЕЛЬЗЯ (иначе «только #машинист» "
              "перестало бы работать)", refused is False)
        g = await s.get(DestGroup, idA)
        check("и флаг у него действительно не встал", g.is_universal is False)

    # ---------------- 4. Отключённая группа возвращается ----------------
    print("\n── 4. Назначение роли возвращает выключенный чат ──")
    async with get_session() as s:
        g = await s.get(DestGroup, idD)
        check("исходно чат выключен", g.disabled is True)
        await repo.set_group_role(s, idD, "free", tenant_id=tid)
    async with get_session() as s:
        g = await s.get(DestGroup, idD)
        check("после назначения роли снова в рассылке", g.disabled is False)
        check("роль «свободная техника» проставлена", g.is_free_tech is True)

    # ---------------- 5. Защита от подделки id ----------------
    print("\n── 5. Чужой тенант не может править наши чаты ──")
    async with get_session() as s:
        bad = await repo.set_group_role(s, idA, "normal", tenant_id=other_id)
        check("set_group_role с чужим tenant_id отказал", bad is False)
        bad2 = await repo.toggle_group_universal(s, idA, tenant_id=other_id)
        check("toggle_group_universal с чужим tenant_id отказал", bad2 is False)
    async with get_session() as s:
        g = await s.get(DestGroup, idA)
        check("роль нашего чата не изменилась", g.is_crew is True)
    async with get_session() as s:
        check("несуществующий id не роняет", await repo.set_group_role(s, 999999, "crew", tenant_id=tid) is False)
        check("неизвестная роль отклоняется", await repo.set_group_role(s, idA, "чепуха", tenant_id=tid) is False)

    # ---------------- 6. Сквозная проверка: рассылка ----------------
    print("\n── 6. Помеченный чат реально выпадает из заявок по категориям ──")
    async with get_session() as s:
        rows = [g for g in await repo.list_groups(s, tid) if not g.disabled]
    refs = [GroupRef(id=g.id, platform=g.platform.value, group_id=g.group_id, title=g.title,
                     category_id=g.category_id, account_id=g.account_id,
                     is_free_tech=g.is_free_tech, is_universal=g.is_universal,
                     is_blacklist=g.is_blacklist, is_crew=g.is_crew) for g in rows]
    sel = select_groups(refs, "telegram", {cat_id}, target=50)
    ids = {g.group_id for g in sel}
    check("обычная заявка НЕ попадает в помеченный вручную чат машинистов", "gA" not in ids)
    check("обычная заявка идёт в технический чат", "gB" in ids)
    check("обычная заявка не идёт в «свободную технику»", "gD" not in ids)
    check("бывший «Экипаж машинистов», размеченный как обычный, заявку ПОЛУЧАЕТ "
          "(ручная правка работает в обе стороны)", "gC" in ids)

    sel_crew = select_groups(refs, "telegram", {cat_id}, target=50, is_crew_req=True)
    ids_crew = {g.group_id for g in sel_crew}
    check("#машинист уходит СТРОГО в помеченный чат экипажа", ids_crew == {"gA"})

    # ---------------- 7. ЖИВОЙ ПРОГОН ИНТЕРФЕЙСА ----------------
    # Не «по коду видно», а фактическим вызовом обработчиков — как нажимает человек.
    print("\n── 7. Прогон интерфейса реальными нажатиями ──")
    from app.tenant import client_bot as CB

    class FakeUser:
        def __init__(self, uid): self.id = uid; self.first_name = "Тест"; self.last_name = ""

    class FakeMsg:
        def __init__(self, uid=771):
            self.from_user = FakeUser(uid); self.message_id = 1
            self.answers = []; self.edits = []
        async def answer(self, text, reply_markup=None, **kw):
            self.answers.append((text, reply_markup)); return self
        async def edit_text(self, text, reply_markup=None, **kw):
            self.edits.append((text, reply_markup)); return self

    class FakeCB:
        def __init__(self, data=""):
            self.from_user = FakeUser(771); self.data = data
            self.message = FakeMsg(); self.alerts = []
        async def answer(self, text="", show_alert=False):
            if text: self.alerts.append(text)

    def last_screen(cb):
        """Последний показанный экран: (текст, кнопки[(подпись, callback)])."""
        src = cb.message.edits or cb.message.answers
        text, markup = src[-1]
        btns = [(b.text, b.callback_data)
                for row in (getattr(markup, "inline_keyboard", None) or []) for b in row]
        return text, btns

    # Экран «Группы и категории» — кнопки подбора быть НЕ должно, новая — должна.
    cb0 = FakeCB("groups")
    await CB.groups_menu(cb0)
    gtxt, gbtns = last_screen(cb0)
    labels = [t for t, _ in gbtns]
    check("кнопки «Умный подбор групп» в меню больше НЕТ (просьба владельца)",
          not any("подбор" in t.lower() for t in labels))
    check("обработчика grp_import тоже не осталось (мёртвых кнопок не держим)",
          not hasattr(CB, "grp_import"))
    check("появилась кнопка «Кому что слать (исключения)»",
          any(d == "grp_roles" for _, d in gbtns))
    check("текст меню объясняет, что чаты подтягиваются сами",
          "сам" in gtxt.lower() and "раз в сутки" in gtxt.lower())

    # Список ролей открывается и показывает наши чаты.
    cb1 = FakeCB("grp_roles")
    await CB.grp_roles(cb1, tid)
    txt1, btns1 = last_screen(cb1)
    check("экран ролей открылся", "Кому что слать" in txt1)
    check("в списке есть кнопки чатов", any(d.startswith("grole:") for _, d in btns1))
    check("чат экипажа помечен значком 👷", any("👷" in t for t, _ in btns1))

    # Карточка чата.
    card_cb = next(d for t, d in btns1 if d.startswith("grole:") and "👷" in t)
    cb2 = FakeCB(card_cb)
    await CB.grp_role_card(cb2, tid)
    txt2, btns2 = last_screen(cb2)
    check("карточка чата открылась", "Сейчас:" in txt2)
    check("в карточке 4 роли на выбор",
          sum(1 for _, d in btns2 if d.startswith("groleset:")) == 4)
    check("текущая роль отмечена галочкой", any(t.startswith("✅") for t, _ in btns2))
    check("у спец-пула переключателя «универсальный» НЕТ",
          not any(d.startswith("grouni:") for _, d in btns2))
    check("есть выход «убрать совсем»", any(d.startswith("grodel:") for _, d in btns2))

    # Нажимаем «Обычный» — роль меняется, экран возвращается к списку.
    set_cb = next(d for t, d in btns2 if d.startswith("groleset:normal:"))
    cb3 = FakeCB(set_cb)
    await CB.grp_role_set(cb3, tid)
    check("нажатие подтверждено человеку", any("Обычный" in a for a in cb3.alerts))
    async with get_session() as s:
        g = await s.get(DestGroup, idA)
    check("роль в БД реально изменилась на обычную", g.is_crew is False)
    _, btns3 = last_screen(cb3)
    check("после смены роли снова показан список", any(d.startswith("grole:") for _, d in btns3))

    # Теперь чат обычный → переключатель «универсальный» должен появиться.
    cb4 = FakeCB(f"grole:{idA}:0")
    await CB.grp_role_card(cb4, tid)
    _, btns4 = last_screen(cb4)
    uni_cb = next((d for _, d in btns4 if d.startswith("grouni:")), None)
    check("у обычного чата переключатель «универсальный» есть", uni_cb is not None)
    cb5 = FakeCB(uni_cb)
    await CB.grp_role_universal(cb5, tid)
    async with get_session() as s:
        g = await s.get(DestGroup, idA)
    check("переключатель реально сработал", g.is_universal is True)

    # Подделка чужого id в callback — человек должен получить внятный отказ.
    cb6 = FakeCB("grole:999999:0")
    await CB.grp_role_card(cb6, tid)
    check("несуществующий чат — понятное сообщение, не падение",
          any("не найден" in a.lower() for a in cb6.alerts))

    # Пагинация не падает на выходе за границы.
    cb7 = FakeCB("grolist:99")
    await CB.grp_roles_page(cb7, tid)
    check("страница за пределами списка не роняет экран", bool(last_screen(cb7)[1]))

    # Удаление прямо из карточки ролей — остаёмся на своём экране.
    cb8 = FakeCB(f"grodel:{idB}:0")
    await CB.grp_role_del(cb8, tid)
    async with get_session() as s:
        g = await s.get(DestGroup, idB)
    check("«убрать совсем» из карточки реально выключает чат", g.disabled is True)
    _, btns8 = last_screen(cb8)
    check("после удаления остаёмся на экране ролей, а не в чужом списке",
          any(d.startswith("grole:") or d == "groups" for _, d in btns8))
    check("выключенный чат пропал из списка ролей",
          not any(d == f"grole:{idB}:0" for _, d in btns8))

    # ---------------------------------------------------------------------
    # ФИЛЬТР ПО РОЛИ. У клиента 661 чат — 83 страницы по 8 штук. Универсальные
    # (те, что получают КАЖДУЮ заявку) перелистыванием не найти, а именно они
    # создали инцидент 10.08: траловый чат с этим флагом набрал катков с
    # миксерами, и админ выгнал наш номер из группы.
    print("\n── Фильтр по роли на экране «Кому что слать» ──")

    async with get_session() as s:
        rows = [g for g in await repo.list_groups(s, tid) if not g.disabled]
        assert len(rows) >= 3, "для проверки фильтра нужно минимум три живых чата"
        # Раскладываем по ролям ЯВНО. Порядок важен: set_group_role снимает
        # is_universal (роль-пул и «получает всё» — взаимоисключающие), поэтому
        # универсальный назначаем ПОСЛЕ остальных и другому чату.
        crew_id, chs_id, uni_id = rows[0].id, rows[1].id, rows[2].id
        await repo.set_group_role(s, crew_id, "crew", tenant_id=tid)
        await repo.set_group_role(s, chs_id, "chs", tenant_id=tid)
        await repo.set_group_role(s, uni_id, "normal", tenant_id=tid)
        if not (await repo.get_group(s, uni_id)).is_universal:
            await repo.toggle_group_universal(s, uni_id, tenant_id=tid)
        uni_ids = [uni_id]

    cb_f = FakeCB("grolist:0|uni")
    await CB.grp_roles_page(cb_f, tid)
    txt_f, btns_f = last_screen(cb_f)
    shown = [d for _, d in btns_f if d.startswith("grole:")]
    check("фильтр «универсальные» показывает только их",
          shown and all(int(d.split(":")[1]) in uni_ids for d in shown))
    check("чат машинистов в этот фильтр не попал",
          f"grole:{crew_id}:0|uni" not in shown)
    check("на экране написано, что показано и сколько", "Показаны" in txt_f)
    check("объяснено, чем опасен универсальный чат", "КАЖДУЮ заявку" in txt_f)

    cb_c = FakeCB("grolist:0|crew")
    await CB.grp_roles_page(cb_c, tid)
    shown_c = [d for _, d in btns_c] if (btns_c := last_screen(cb_c)[1]) else []
    check("фильтр «машинисты» показывает чат машинистов",
          f"grole:{crew_id}:0|crew" in shown_c)
    check("и не показывает ЧС-чат", f"grole:{chs_id}:0|crew" not in shown_c)

    check("кнопки-фильтры на экране есть",
          any(d.startswith("grolist:0|") for _, d in btns_f))
    check("счётчик в подписи фильтра проставлен",
          any("(" in t and d.startswith("grolist:0|") for t, d in btns_f))

    # Фильтр обязан переживать действие: правишь роль — возвращаешься туда же.
    if uni_ids:
        cb_keep = FakeCB(f"grouni:{uni_ids[0]}:0|uni")
        await CB.grp_role_universal(cb_keep, tid)
        _, btns_k = last_screen(cb_keep)
        check("после переключения флага остаёмся в том же фильтре",
              any(d.endswith("|uni") for _, d in btns_k))

    # Старые кнопки (нарисованные до появления фильтра) не должны падать.
    cb_old = FakeCB("grolist:0")
    await CB.grp_roles_page(cb_old, tid)
    check("кнопка старого формата «grolist:0» работает",
          bool(last_screen(cb_old)[1]))
    cb_bad = FakeCB("grolist:0|мусор")
    await CB.grp_roles_page(cb_bad, tid)
    check("мусор в имени фильтра не роняет экран — показываем всё",
          "Все" in last_screen(cb_bad)[0])

    await dispose()
    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
