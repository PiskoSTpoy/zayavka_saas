# -*- coding: utf-8 -*-
"""
Главный (регистрационный) бот — точка входа для новых клиентов.

Сценарий:
  /start → знакомство → «Оформить» → название конторы → оплата/активация →
  авто-создание клиентского бота (BotFather) → выдача клиенту его @бота.

Оплата на старте: YOOKASSA_MODE=manual → админ активирует кнопкой. Реальную
ЮKassa подключаем в payments/ (Фаза 3), интерфейс тут уже готов.
"""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app import config, repo
from app.db import get_session
from app.models import TenantStatus
from app.provisioning import botfather

log = logging.getLogger("registrar")
router = Router()

# Живой объект главного бота — чтобы движок мог написать владельцу НЕ в ответ на
# его сообщение, а по своей инициативе (суточный дайджест лидов с кнопкой
# подтверждения рассылки). Ставится в run.py сразу после build_dispatcher.
# None означает «витрина не поднята» (REGISTRAR_BOT_TOKEN пуст — рабочий режим,
# когда у клиента только кабинет); вызывающий обязан иметь фолбэк.
MAIN_BOT = None


def set_main_bot(bot) -> None:
    global MAIN_BOT
    MAIN_BOT = bot


def get_main_bot():
    return MAIN_BOT


class Onboard(StatesGroup):
    company_name = State()
    paste_token = State()  # ручной фолбэк, если авто-создание не сработало


def _is_admin(user_id: int) -> bool:
    """СТРОГО по списку ADMIN_TG_IDS.

    Раньше при пустом списке админом считался ЛЮБОЙ («бутстрап»), а в боевом .env
    список пуст — то есть любой человек мог выдать себе подписку и запустить
    провижининг ботов с личного номера владельца. Свой id: команда /myid.

    OPEN_ACCESS=1 (тестовый режим) намеренно возвращает эту дыру — только на
    время закрытого теста, в бою флаг обязан быть выключен.
    """
    if config.OPEN_ACCESS:
        return True
    return bool(config.ADMIN_TG_IDS) and user_id in config.ADMIN_TG_IDS


def _kb(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
    ])


WELCOME = (
    "👋 Здравствуйте! Это сервис <b>автоматической рассылки заявок по "
    "спецтехнике</b> — для тех, кто ищет или предлагает технику (краны, "
    "экскаваторы, самосвалы, манипуляторы и т.д.) через групповые чаты в "
    "WhatsApp, Telegram и MAX.\n\n"

    "<b>Проблема, которую решаем:</b> обычно заявку на технику приходится "
    "вручную копировать и вставлять в десятки чатов одну за другой — это "
    "долго и легко забыть половину чатов.\n\n"

    "<b>Как работает у нас:</b>\n"
    "1️⃣ Вы подключаете свои рабочие номера/аккаунты (WhatsApp, Telegram, "
    "MAX) — на это уходит пара минут.\n"
    "2️⃣ Пишете заявку ОДИН раз (например, «нужен кран 25 тонн, Одинцово, "
    "+7...») с хештегом <code>#заявка</code>.\n"
    "3️⃣ Сервис САМ раскидывает её по всем нужным группам — по типу техники, "
    "без ручного копирования.\n\n"

    "После оформления вы получаете <b>своего личного бота-кабинет</b>: там "
    "подключаете номера, настраиваете категории техники и группы, приглашаете "
    "сотрудников — всё в пару кликов, без техподготовки.\n\n"

    "ℹ️ <b>Сразу о WhatsApp, чтобы не пугало.</b> WhatsApp работает через "
    "«связанное устройство», и оно периодически теряет связь и поднимается "
    "обратно — так устроен сам мессенджер. Бот переподключает его "
    "автоматически, от вас ничего не требуется. В первые сутки после привязки "
    "переподключения самые частые (докачивается история чатов) — это нормально, "
    "<b>дайте день</b>, дальше связь ровная. Привязывать номер заново нужно "
    "только если бот прямо попросит об этом.\n\n"

    "Сейчас период <b>бесплатного тестирования</b> — можно попробовать без "
    "оплаты и посмотреть, подходит ли вам."
)


@router.message(CommandStart())
async def cmd_start(msg: Message, state: FSMContext):
    await state.clear()
    # Реф-ссылка `?start=ref_<tid>`: запоминаем, кто привёл (до создания тенанта).
    args = (msg.text or "").split(maxsplit=1)
    if len(args) > 1 and args[1].startswith("ref_"):
        try:
            referrer_tid = int(args[1][len("ref_"):])
        except ValueError:
            referrer_tid = 0
        if referrer_tid:
            async with get_session() as s:
                added = await repo.set_pending_referral(s, msg.from_user.id, referrer_tid)
            if added:
                await msg.answer("🤝 Вы пришли по приглашению партнёра — спасибо! "
                                 "Оформляйте подключение как обычно.")

    async with get_session() as s:
        tenants = await repo.list_tenants_by_owner(s, msg.from_user.id)
        with_bots = [t for t in tenants if t.client_bot_username]

    # Панель контактов и подключения аккаунтов — только владельцу сервиса.
    admin_row = ([[("👥 Контакты и рассылка", "leads_panel")],
                  [("🛠 Админ-панель", "admin_panel")]]
                 if _is_admin(msg.from_user.id) else [])
    ref_row = [[("🤝 Реферальная программа", "referral")]]

    if with_bots:
        # У пользователя УЖЕ есть боты рассылки — показываем список и даём создать ещё.
        lines = ["✅ <b>Ваши боты рассылки:</b>\n"]
        for t in with_bots:
            lines.append(f"  • @{t.client_bot_username} — {_esc(t.company_name) or 'без названия'}")
        lines.append("\nОткройте нужного бота и настраивайте рассылку, или создайте ещё одного.")
        await msg.answer(
            "\n".join(lines),
            reply_markup=_kb([[("➕ Создать ещё бота рассылки", "onboard")]]
                             + ref_row + admin_row),
        )
        return

    await msg.answer(WELCOME, reply_markup=_kb(
        [[("🚀 Оформить подключение", "onboard")]] + ref_row + admin_row))


@router.callback_query(F.data == "goto_bot")
async def cb_goto_bot(cb: CallbackQuery):
    """Кнопка «⚙️ Мой бот» — раньше была без обработчика: нажатие ничего не делало
    и висел «часик» загрузки."""
    async with get_session() as s:
        t = await repo.get_tenant_by_owner(s, cb.from_user.id)
        uname = t.client_bot_username if t else ""
    await cb.answer()
    if uname:
        await cb.message.answer(f"Ваш кабинет: @{uname}\nhttps://t.me/{uname}")
    else:
        await cb.message.answer("Кабинет ещё не создан. Нажмите «🚀 Оформить подключение».")


@router.message(Command("myid"))
async def cmd_myid(msg: Message):
    await msg.answer(
        f"Ваш Telegram ID: <code>{msg.from_user.id}</code>\n"
        "Впишите его в <code>ADMIN_TG_IDS</code> в .env, чтобы стать администратором."
    )


# ------------------------------ админ-панель --------------------------------
async def _render_admin(target, uid: int):
    """Панель супер-админа: глобальные переключатели сервиса — общие на ВСЕ
    боты платформы (registrar + marketplace + будущие), т.к. хранятся в
    едином AppSetting, а не привязаны к конкретному тенанту."""
    async with get_session() as s:
        promo = await repo.get_promo(s)
        tenants = await repo.all_tenants_with_bot(s)
        free_mode = await repo.is_platform_free(s)
        trial_days = await repo.get_trial_days(s)
        bots = await repo.admin_bot_stats(s)
        day = await repo.admin_request_stats(s, days=1)
        week = await repo.admin_request_stats(s, days=7)
    on = promo["enabled"]
    preview = promo["text"].replace("{bot}", "@ваш_бот")
    price_line = (
        "Новые кабинеты подключаются СРАЗУ без оплаты, пробный период не тратится.\n\n"
        if free_mode else
        "Новые кабинеты платят или используют пробный период.\n\n"
    )

    # СЛОТЫ BOTFATHER. Лимит 20 ботов на Telegram-аккаунт — узкое место всего
    # подключения новых клиентов, и упереться в него нельзя незаметно.
    warn = ""
    if bots["left"] <= 0:
        warn = ("\n🚨 <b>Слоты кончились.</b> Новых ботов создать нельзя — просите "
                "клиентов присылать токен своего бота (кнопка есть в онбординге) "
                "или заведите второй Telegram-аккаунт под провижининг.")
    elif bots["left"] <= 3:
        warn = "\n⚠️ Слоты на исходе — пора готовить запасной вариант."
    unknown = (f" · до учёта источника: {bots['unknown']}" if bots["unknown"] else "")

    delivered_line = (
        f"отправлено <b>{_msgs_word(day['delivered'])}</b>"
        if day["requests"] else "заявок не было")

    txt = (
        "🛠 <b>Админ-панель</b>\n\n"
        f"🤖 <b>Боты кабинетов: {bots['total']}</b> "
        f"(за сутки +{bots['today']})\n"
        f"  • создано нами: {bots['ours']} — это и есть расход лимита\n"
        f"  • клиент принёс свой: {bots['theirs']}{unknown}\n"
        f"  • <b>свободных слотов: {bots['left']} из {bots['limit']}</b>{warn}\n\n"
        f"📈 <b>Заявки за сутки:</b> {_requests_word(day['requests'])}, {delivered_line}\n"
        f"За неделю: {_requests_word(week['requests'])}, {_msgs_word(week['delivered'])} · "
        f"контор в работе: {len(day['tenants'])}\n\n"
        f"💰 <b>Тариф для новых клиентов:</b> {'🟢 БЕСПЛАТНО (акция)' if free_mode else '🔴 платно'}\n"
        f"{price_line}"
        f"⏳ <b>Пробный период:</b> {trial_days} дн. — изменить: <code>/trial_days N</code>\n\n"
        f"📣 <b>Реклама под заявками:</b> {'🟢 ВКЛючена' if on else '🔴 выключена'}\n"
        "Подпись добавляется под текстом КАЖДОЙ заявки во всех чатах (TG/MAX/WhatsApp) "
        "у всех клиентов — это приводит новых клиентов.\n\n"
        f"Текущий текст подписи:\n<code>{_esc(preview)}</code>\n\n"
        "Изменить текст: <code>/promo текст подписи</code> "
        "(в тексте <code>{bot}</code> заменится на имя этого бота)."
    )
    rows = [[("🧪 Готово к запуску", "admin_ready")],
            [("📊 Заявки по конторам", "admin_req")],
            [("🔴 Сделать платным" if free_mode else "🟢 Сделать бесплатным (акция)", "admin_toggle_free")],
            [("📣 Выключить рекламу" if on else "📣 Включить рекламу", "admin_promo_toggle")],
            [("🔄 Обновить", "admin_panel")]]
    await target.answer(txt, reply_markup=_kb(rows))


async def _render_ready(target, uid: int):
    """Экран «Готово к запуску»: всё подготовленное, но выключенное.

    Смысл экрана — чтобы включение не требовало лезть в код. Каждая строка
    говорит, что фича делает и чем рискует, а кнопка рядом её включает.
    """
    async with get_session() as s:
        promo = await repo.get_promo(s)
        track = await repo.get_track_replies(s)
        touch_days = await repo.get_second_touch_days(s)
        watch = (await repo.get_setting(s, "watch_channels", "0")) == "1"
        ref_days = await repo.get_referral_nudge_days(s)
        quiet = [(t.company_name, getattr(t, "quiet_from", 0), getattr(t, "quiet_to", 0))
                 for t in await repo.all_tenants_with_bot(s)]
    quiet_on = [q for q in quiet if q[1] != q[2]]

    def mark(on: bool) -> str:
        return "🟢 включено" if on else "⚪️ выключено"

    txt = (
        "🧪 <b>Готово к запуску</b>\n\n"
        "Всё перечисленное написано и проверено тестами, но <b>не влияет на работу"
        "</b>, пока вы не включите. Подробности и цифры — в файле "
        "<code>ПЛАН_РОСТА.md</code>.\n\n"

        f"📣 <b>Подпись под заявками</b> — {mark(promo['enabled'])}\n"
        "Строка о нас под каждой разосланной заявкой: около 1 856 показов в неделю "
        "в чатах спецтехники. У платящих контор подписи нет.\n"
        "⚠️ Перед включением предупредите клиентов — это их сообщения.\n\n"

        f"💬 <b>Отклики на заявки</b> — {mark(track)}\n"
        "Ловим, кто ответил на заявку в чатах (WhatsApp и Telegram), и показываем "
        "в вечерней сводке. Единственная цифра, отвечающая на вопрос «был ли толк».\n\n"

        f"🔁 <b>Второе касание в рассылке</b> — "
        f"{('🟢 через ' + str(touch_days) + ' дн.') if touch_days else '⚪️ выключено'}\n"
        "Тем, кто не ответил на первое сообщение, уходит второе — другим текстом. "
        "Третьего не бывает никогда.\n\n"

        f"🤝 <b>Напоминание о реферальной программе</b> — "
        f"{('🟢 через ' + str(ref_days) + ' дн.') if ref_days else '⚪️ выключено'}\n"
        "Через неделю работы клиент получает свои цифры и ссылку с "
        f"{repo.REFERRAL_PERCENT}%. Молчунам не пишем.\n\n"

        f"🔴 <b>Присмотр за каналами</b> — {mark(watch)}\n"
        "Если у клиента слетит Telegram или MAX, бот сразу скажет ему об этом. "
        "Сейчас такой присмотр есть только у WhatsApp: остальные каналы падают "
        "молча, и человек теряет день, не зная, что рассылка встала.\n\n"

        f"🌙 <b>Тихие часы</b> — "
        + (f"🟢 у {len(quiet_on)} контор" if quiet_on else "⚪️ выключено у всех") + "\n"
        "Ночная заявка ждёт утра, а не будит чаты. Включается каждой конторе "
        "отдельно кнопкой ниже (окно 22:00–08:00)."
    )
    rows = [
        [("📣 Подпись: выключить" if promo["enabled"] else "📣 Подпись: включить",
          "rdy_promo")],
        [("💬 Отклики: выключить" if track else "💬 Отклики: включить", "rdy_track")],
        [("🔁 Второе касание: выключить" if touch_days else "🔁 Второе касание: через 5 дн.",
          "rdy_touch")],
        [("🤝 Реф-напоминание: выключить" if ref_days else "🤝 Реф-напоминание: через 7 дн.",
          "rdy_ref")],
        [("🔴 Присмотр за каналами: выключить" if watch
          else "🔴 Присмотр за каналами: включить", "rdy_watch")],
        [("🌙 Тихие часы всем: выключить" if quiet_on else "🌙 Тихие часы всем: 22–08",
          "rdy_quiet")],
        [("🔄 Обновить", "admin_ready")],
        [("⬅️ В админ-панель", "admin_panel")],
    ]
    await target.answer(txt, reply_markup=_kb(rows))


@router.callback_query(F.data == "admin_ready")
async def cb_admin_ready(cb: CallbackQuery):
    if not _is_admin(cb.from_user.id):
        await cb.answer("Только для администратора сервиса.", show_alert=True)
        return
    await cb.answer()
    await _render_ready(cb.message, cb.from_user.id)


@router.callback_query(F.data.startswith("rdy_"))
async def cb_ready_toggle(cb: CallbackQuery):
    """Переключатели подготовленных фич. Каждый — отдельная кнопка, без сюрпризов."""
    if not _is_admin(cb.from_user.id):
        await cb.answer("Только для администратора сервиса.", show_alert=True)
        return
    what = cb.data.split("_", 1)[1]
    async with get_session() as s:
        if what == "promo":
            now = (await repo.get_promo(s))["enabled"]
            await repo.set_promo_enabled(s, not now)
            msg = "Подпись включена" if not now else "Подпись выключена"
        elif what == "track":
            now = await repo.get_track_replies(s)
            await repo.set_track_replies(s, not now)
            msg = "Отклики отслеживаем" if not now else "Отслеживание откликов выключено"
        elif what == "touch":
            now = await repo.get_second_touch_days(s)
            await repo.set_second_touch_days(s, 0 if now else 5)
            msg = "Второе касание выключено" if now else "Второе касание: через 5 дней"
        elif what == "ref":
            now = await repo.get_referral_nudge_days(s)
            await repo.set_referral_nudge_days(s, 0 if now else 7)
            msg = ("Реф-напоминание выключено" if now
                   else "Реф-напоминание: через 7 дней работы")
        elif what == "watch":
            now = (await repo.get_setting(s, "watch_channels", "0")) == "1"
            await repo.set_setting(s, "watch_channels", "0" if now else "1")
            msg = ("Присмотр за каналами выключен" if now
                   else "Следим за Telegram и MAX")
        elif what == "quiet":
            tenants = await repo.all_tenants_with_bot(s)
            on = any(getattr(t, "quiet_from", 0) != getattr(t, "quiet_to", 0)
                     for t in tenants)
            for t in tenants:
                await repo.set_quiet_hours(s, t.id, 0, 0) if on else \
                    await repo.set_quiet_hours(s, t.id, 22, 8)
            msg = ("Тихие часы выключены у всех" if on
                   else "Тихие часы 22:00–08:00 включены всем конторам")
        else:
            await cb.answer("Неизвестный переключатель", show_alert=True)
            return
    await cb.answer(msg + " ✅", show_alert=False)
    await _render_ready(cb.message, cb.from_user.id)


@router.callback_query(F.data == "admin_req")
async def cb_admin_requests(cb: CallbackQuery):
    """Разбивка «сколько заявок разослано» по конторам — за сутки и за неделю.

    В самой панели держим только итог: там уже плотно, а владельцу важно видеть,
    КТО реально пользуется сервисом, а кто подключился и молчит."""
    if not _is_admin(cb.from_user.id):
        await cb.answer("Только для администратора сервиса.", show_alert=True)
        return
    await cb.answer()
    async with get_session() as s:
        day = await repo.admin_request_stats(s, days=1)
        week = await repo.admin_request_stats(s, days=7)
        names = {t.id: (t.company_name or f"контора #{t.id}")
                 for t in await repo.all_tenants_with_bot(s)}
    lines = ["📊 <b>Заявки по конторам</b>\n",
             f"<b>За сутки:</b> {_requests_word(day['requests'])}, "
             f"отправлено {_msgs_word(day['delivered'])}"]
    if day["tenants"]:
        for tid, d in sorted(day["tenants"].items(), key=lambda x: -x[1]["requests"]):
            lines.append(f"  • {_esc(names.get(tid, f'контора #{tid}'))}: "
                         f"{_requests_word(d['requests'])} → {_msgs_word(d['delivered'])}")
    else:
        lines.append("  за последние сутки заявок не было")
    lines.append(f"\n<b>За неделю:</b> {_requests_word(week['requests'])}, "
                 f"отправлено {_msgs_word(week['delivered'])}")
    for tid, d in sorted(week["tenants"].items(), key=lambda x: -x[1]["requests"]):
        lines.append(f"  • {_esc(names.get(tid, f'контора #{tid}'))}: "
                     f"{_requests_word(d['requests'])} → {_msgs_word(d['delivered'])}")
    # Молчуны — те, у кого бот есть, а заявок за неделю ноль. Это кандидаты на
    # «позвонить и спросить, что не так», а не просто пустая строка в отчёте.
    silent = [nm for tid, nm in names.items() if tid not in week["tenants"]]
    if silent:
        lines.append(f"\n😴 <b>Молчат неделю ({len(silent)}):</b> "
                     + ", ".join(_esc(x) for x in silent[:12]))
    await cb.message.answer("\n".join(lines),
                            reply_markup=_kb([[("⬅️ В админ-панель", "admin_panel")]]))


def _esc(v) -> str:
    return (str(v or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _plural(n: int, one: str, few: str, many: str) -> str:
    """«1 заявка / 2 заявки / 5 заявок». Цифры владелец читает каждый день, и
    «24 заявок» в сводке выглядит как недоделка."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def _requests_word(n: int) -> str:
    return f"{n} {_plural(n, 'заявка', 'заявки', 'заявок')}"


def _msgs_word(n: int) -> str:
    """Отправленные сообщения, а не «чаты».

    В БД это groups_delivered — сколько чатов реально приняли заявку, и это же
    число отправленных сообщений (в каждый чат уходит ровно одно). Но владельцу
    важен объём отправленного, а «772 чата» читается как «столько чатов у нас
    есть» — просьба 11.08 называть вещи своими именами."""
    return f"{n} {_plural(n, 'сообщение', 'сообщения', 'сообщений')}"


@router.message(Command("admin"))
async def cmd_admin(msg: Message):
    if not _is_admin(msg.from_user.id):
        await msg.answer("Команда только для администратора сервиса.")
        return
    await _render_admin(msg, msg.from_user.id)


@router.callback_query(F.data == "admin_panel")
async def cb_admin_panel(cb: CallbackQuery):
    if not _is_admin(cb.from_user.id):
        await cb.answer("Только для администратора", show_alert=True)
        return
    await _render_admin(cb.message, cb.from_user.id)
    await cb.answer()


@router.callback_query(F.data == "admin_promo_toggle")
async def cb_admin_promo_toggle(cb: CallbackQuery):
    if not _is_admin(cb.from_user.id):
        await cb.answer("Только для администратора", show_alert=True)
        return
    async with get_session() as s:
        promo = await repo.get_promo(s)
        await repo.set_promo_enabled(s, not promo["enabled"])
        now_on = not promo["enabled"]
    await cb.answer("Реклама включена" if now_on else "Реклама выключена")
    await _render_admin(cb.message, cb.from_user.id)


@router.message(Command("promo"))
async def cmd_promo(msg: Message):
    if not _is_admin(msg.from_user.id):
        await msg.answer("Команда только для администратора сервиса.")
        return
    parts = (msg.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await msg.answer(
            "Использование: <code>/promo текст подписи</code>\n"
            "Пример: <code>/promo — — —\n📣 Рассылка заявок по спецтехнике: {bot}</code>\n"
            "<code>{bot}</code> в тексте заменится на имя этого бота.")
        return
    async with get_session() as s:
        await repo.set_promo_text(s, parts[1])
    await msg.answer("✅ Текст рекламной подписи обновлён.")
    await _render_admin(msg, msg.from_user.id)


@router.callback_query(F.data == "admin_toggle_free")
async def cb_admin_toggle_free(cb: CallbackQuery):
    """Рубильник «весь сервис временно бесплатный» — общий на ВСЕ боты
    платформы (см. repo.is_platform_free/set_platform_free)."""
    if not _is_admin(cb.from_user.id):
        await cb.answer("Только для администратора", show_alert=True)
        return
    async with get_session() as s:
        cur = await repo.is_platform_free(s)
        await repo.set_platform_free(s, not cur)
        now_on = not cur
    await cb.answer("Сервис бесплатный для новых клиентов" if now_on else "Сервис снова платный")
    await _render_admin(cb.message, cb.from_user.id)


@router.message(Command("trial_days"))
async def cmd_trial_days(msg: Message):
    if not _is_admin(msg.from_user.id):
        await msg.answer("Команда только для администратора сервиса.")
        return
    parts = (msg.text or "").split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""
    if not arg.isdigit() or int(arg) <= 0:
        async with get_session() as s:
            cur = await repo.get_trial_days(s)
        await msg.answer(
            f"Сейчас: <b>{cur}</b> дн.\n"
            "Использование: <code>/trial_days N</code> — целое число дней больше 0.\n"
            "Пример: <code>/trial_days 7</code>")
        return
    days = int(arg)
    async with get_session() as s:
        await repo.set_trial_days(s, days)
    await msg.answer(f"✅ Пробный период теперь: {days} дн.")
    await _render_admin(msg, msg.from_user.id)


# --------------------------- реферальная программа --------------------------
async def _render_referral(target, uid: int, bot):
    """Экран реферальной программы для владельца."""
    async with get_session() as s:
        t = await repo.get_tenant_by_owner(s, uid)
        if t is None:
            await target.answer(
                "🤝 <b>Реферальная программа</b>\n\n"
                "Сначала оформите своё подключение — после этого появится ваша "
                "личная ссылка. Приглашайте партнёров и получайте "
                f"<b>{repo.REFERRAL_PERCENT}%</b> с каждой их оплаты.",
                reply_markup=_kb([[("🚀 Оформить подключение", "onboard")]]))
            return
        stats = await repo.referral_stats(s, t.id)
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{t.id}"
    await target.answer(
        "🤝 <b>Реферальная программа</b>\n\n"
        f"Приглашайте компании по своей ссылке — и получайте "
        f"<b>{repo.REFERRAL_PERCENT}%</b> с каждой их оплаты (выплата в USDT).\n\n"
        f"👥 Приглашено: <b>{stats['referred_count']}</b>\n"
        f"💳 Оплатили: <b>{stats['paid_conversions']}</b>\n"
        f"💰 Всего начислено: <b>{stats['total_rub']} ₽</b>\n"
        f"⏳ К выплате: <b>{stats['unpaid_rub']} ₽</b>\n\n"
        f"Ваша ссылка:\n<code>{link}</code>\n\n"
        "Отправьте её партнёру. Как только он оплатит — вам придёт уведомление, "
        "а сумма к выплате обновится здесь.",
        reply_markup=_kb([[("🔄 Обновить", "referral")]]))


@router.callback_query(F.data == "referral")
async def cb_referral(cb: CallbackQuery):
    await _render_referral(cb.message, cb.from_user.id, cb.bot)
    await cb.answer()


@router.message(Command("payouts"))
async def cmd_payouts(msg: Message):
    """Админ: кому и сколько нужно выплатить по рефералке."""
    if not _is_admin(msg.from_user.id):
        await msg.answer("Команда только для администратора сервиса.")
        return
    async with get_session() as s:
        earns = await repo.all_referral_earnings(s, only_unpaid=True)
        by_ref: dict[int, int] = {}
        for e in earns:
            by_ref[e.referrer_tenant_id] = by_ref.get(e.referrer_tenant_id, 0) + e.amount_rub
        lines = ["💸 <b>К выплате по рефералке (USDT-эквивалент от суммы в ₽):</b>\n"]
        if not by_ref:
            lines.append("Нет неоплаченных начислений.")
        for ref_tid, total in sorted(by_ref.items(), key=lambda x: -x[1]):
            rt = await repo.get_tenant(s, ref_tid)
            who = f"@{rt.client_bot_username}" if rt and rt.client_bot_username else f"tenant {ref_tid}"
            owner = rt.owner_tg_id if rt else "?"
            lines.append(f"  • {who} (tg {owner}): <b>{total} ₽</b>")
    await msg.answer("\n".join(lines))


@router.callback_query(F.data == "onboard")
async def cb_onboard(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Onboard.company_name)
    await cb.message.answer(
        "Как называется ваша компания? Впишите название — оно будет в заголовке "
        "чата заявок и в подписи.\n\n<i>Например: ООО «СпецТрансАренда»</i>"
    )
    await cb.answer()


@router.message(Onboard.company_name, F.text)
async def got_company(msg: Message, state: FSMContext):
    name = msg.text.strip()
    if len(name) < 2:
        await msg.answer("Слишком короткое название. Впишите ещё раз.")
        return
    async with get_session() as s:
        # Каждое «Оформить/Создать ещё» = НОВЫЙ кабинет-бот. Переиспользуем ТОЛЬКО
        # свежую контору БЕЗ бота (если пользователь оформляет и не дошёл до оплаты),
        # чтобы не плодить пустышки; если все конторы уже с ботами — создаём новую.
        t = await repo.latest_botless_tenant(s, msg.from_user.id)
        if t is None:
            t = await repo.create_tenant(s, msg.from_user.id, company_name=name)
            # привязать реферера, если пользователь пришёл по реф-ссылке
            await repo.apply_pending_referral(s, t.id, msg.from_user.id)
        else:
            await repo.set_company_name(s, t.id, name)
        tid = t.id
        free_mode = await repo.is_platform_free(s)
        # Бесплатный период — снижаем барьер входа: клиент пробует БЕЗ оплаты, видит
        # реальные заявки, потом платит. Кнопку показываем, только если владелец
        # триал ещё не использовал (иначе — сразу к оплате).
        trial_avail = not free_mode and not await repo.owner_used_trial(s, msg.from_user.id)
        trial_days = await repo.get_trial_days(s) if trial_avail else 0
    await state.clear()

    price = config.DEFAULT_PLAN_PRICE_RUB
    days = config.DEFAULT_PLAN_DAYS
    term = "доступ навсегда, разовая оплата" if days <= 0 else f"доступ на {days} дней"
    # tenant_id несём в callback — у пользователя может быть несколько ботов,
    # и оплата/активация должны попасть именно в ЭТУ новую контору.
    if free_mode:
        # Общий рубильник «весь сервис временно бесплатный» (акция админа) — минуя
        # оплату/триал вообще, никакого «потратил свой единственный триал зря».
        rows = [[("🚀 Подключить бесплатно", f"free:{tid}")]]
        if _is_admin(msg.from_user.id):
            rows.append([("🛠 Активировать вручную (админ)", f"admin_activate:{tid}")])
        await msg.answer(
            f"Компания сохранена: <b>{name}</b>.\n\n"
            f"🎉 <b>Сейчас акция — сервис бесплатный</b>, без оплаты и карты.\n\n"
            f"Создастся ваш личный бот-кабинет: подключите неограниченное число рабочих "
            f"номеров и пригласите сотрудников — заново платить им не нужно.",
            reply_markup=_kb(rows),
        )
        return
    rows = []
    if trial_avail:
        rows.append([(f"🎁 Попробовать {trial_days} дней бесплатно", f"trial:{tid}")])
    rows.append([("💳 Оплатить", f"pay:{tid}")])
    if _is_admin(msg.from_user.id):
        rows.append([("🛠 Активировать вручную (админ)", f"admin_activate:{tid}")])
    trial_line = (f"🎁 <b>Первые {trial_days} дней — бесплатно</b>, без оплаты и карты. "
                  f"Подключите номера, поймайте первые заявки — и решайте.\n\n" if trial_avail else "")
    await msg.answer(
        f"Компания сохранена: <b>{name}</b>.\n\n"
        f"{trial_line}"
        f"Тариф: <b>{price} ₽</b> — {term}.\n"
        f"Создастся ваш личный бот-кабинет: подключите неограниченное число рабочих "
        f"номеров и пригласите сотрудников — заново платить им не нужно.",
        reply_markup=_kb(rows),
    )


@router.callback_query(F.data.startswith("trial:"))
async def cb_trial(cb: CallbackQuery, state: FSMContext):
    """Самообслуживаемый бесплатный период: выдаём текущий срок триала (админ
    может поменять его командой /trial_days) и СРАЗУ создаём бот-кабинет (как
    после оплаты). Один триал на владельца."""
    try:
        tid = int(cb.data.split(":")[1])
    except (ValueError, IndexError):
        await cb.answer(); return
    async with get_session() as s:
        t = await repo.get_tenant(s, tid)
        if t is None or int(t.owner_tg_id) != cb.from_user.id:
            await cb.answer("Это не ваш кабинет.", show_alert=True); return
        if t.client_bot_token_enc:
            await cb.answer("Бот уже создан.", show_alert=True); return
        trial_days = await repo.get_trial_days(s)
        granted = await repo.grant_trial(s, tid, cb.from_user.id, days=trial_days)
        company = t.company_name
        if granted:
            await repo.set_tenant_status(s, tid, TenantStatus.provisioning)
    if not granted:
        await cb.message.answer(
            "🎁 Бесплатный период вы уже использовали. Чтобы подключить этот кабинет — "
            "«💳 Оплатить».")
        await cb.answer(); return
    await cb.message.answer(
        f"🎁 Готово! <b>{trial_days} дней бесплатно</b> активированы.\n"
        f"Создаю ваш бот-кабинет…")
    await cb.answer()
    await _provision(cb.message, tid, company, state)


@router.callback_query(F.data.startswith("free:"))
async def cb_free(cb: CallbackQuery, state: FSMContext):
    """Самообслуживаемое подключение по общему рубильнику «сервис временно
    бесплатный» (админ включил акцию через /admin) — БЕЗ оплаты и БЕЗ траты
    личного пробного периода владельца (это отдельная механика от grant_trial)."""
    try:
        tid = int(cb.data.split(":")[1])
    except (ValueError, IndexError):
        await cb.answer(); return
    async with get_session() as s:
        t = await repo.get_tenant(s, tid)
        if t is None or int(t.owner_tg_id) != cb.from_user.id:
            await cb.answer("Это не ваш кабинет.", show_alert=True); return
        if t.client_bot_token_enc:
            await cb.answer("Бот уже создан.", show_alert=True); return
        if not await repo.is_platform_free(s):
            # рубильник выключили ровно между показом кнопки и нажатием — не даём
            # бесплатно молча, просим обновить экран, а не тихо просим оплату.
            await cb.answer("Бесплатный доступ сейчас недоступен — нажмите /start ещё раз.",
                            show_alert=True)
            return
        await repo.activate_subscription(s, tid, days=0)
        company = t.company_name
        await repo.set_tenant_status(s, tid, TenantStatus.provisioning)
    await cb.message.answer("🎉 Готово! Бесплатный доступ активирован.\nСоздаю ваш бот-кабинет…")
    await cb.answer()
    await _provision(cb.message, tid, company, state)


@router.callback_query(F.data.startswith("pay"))
async def cb_pay(cb: CallbackQuery, state: FSMContext):
    """Оплата подписки через ЮKassa (разовый платёж).

    callback: `pay` (продление основного кабинета) или `pay:{tid}` (оплата
    КОНКРЕТНОЙ новой конторы — у пользователя может быть несколько ботов).
    Ссылку на оплату отдаём кнопкой, а статус ДОСПРАШИВАЕМ сами: сервис живёт на
    компьютере владельца, публичного адреса для вебхука ЮKassa нет.
    """
    from app.payments import is_configured, create_payment

    parts = (cb.data or "").split(":", 1)
    tid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    async with get_session() as s:
        if tid:
            t = await repo.get_tenant(s, tid)
            # чужой tenant в callback не оплачиваем (подмена)
            if t is not None and t.owner_tg_id != cb.from_user.id:
                t = None
        else:
            t = await repo.get_tenant_by_owner(s, cb.from_user.id)
    if t is None:
        await cb.answer()
        await cb.message.answer("Сначала укажите название компании — «🚀 Оформить подключение».")
        return

    if not is_configured():
        await cb.answer()
        await cb.message.answer(
            "💳 Онлайн-оплата пока не подключена. Напишите администратору — "
            "доступ включат вручную, и бот создастся автоматически."
        )
        log.warning("оплата запрошена, но ключи ЮKassa не заданы (.env)")
        return

    await cb.answer("Готовлю оплату…")
    price = config.DEFAULT_PLAN_PRICE_RUB
    days = config.DEFAULT_PLAN_DAYS
    term_short = "бессрочный доступ" if days <= 0 else f"{days} дн"
    me = await cb.bot.get_me()
    res = await create_payment(
        amount_rub=price,
        description=f"Рассылка заявок ({term_short}) — {t.company_name}"[:128],
        return_url=f"https://t.me/{me.username}",
        metadata={"tenant_id": str(t.id)},
    )
    if res.get("error") or not res.get("url"):
        await cb.message.answer(
            "⚠️ Не удалось создать платёж. Попробуйте ещё раз или напишите администратору."
        )
        return

    async with get_session() as s:
        await repo.add_payment(s, t.id, price, external_id=res["id"])

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💳 Оплатить {price} ₽", url=res["url"])]
    ])
    line = ("разовая оплата — доступ навсегда" if days <= 0
            else f"доступ на {days} дней")
    await cb.message.answer(
        f"Счёт на <b>{price} ₽</b> — {line}.\n\n"
        "Нажмите кнопку, оплатите — и вернитесь в этот чат. Кабинет создастся "
        "автоматически в течение минуты. К нему можно будет подключить любое число "
        "своих рабочих номеров и пригласить сотрудников без доплаты.",
        reply_markup=kb,
    )
    # следим за платежом в фоне: подтверждения от ЮKassa нам приходить некуда
    asyncio.create_task(_watch_payment(cb.bot, cb.from_user.id, t.id, res["id"], state))


async def _watch_payment(bot, chat_id: int, tenant_id: int, payment_id: str,
                         state: FSMContext | None = None):
    """Дождаться оплаты и включить подписку. Ровно один раз на платёж."""
    from app.payments import wait_for_payment, FINAL_OK
    try:
        status = await wait_for_payment(payment_id)
        async with get_session() as s:
            newly_paid = await repo.set_payment_status(s, payment_id, status)
        if status != FINAL_OK:
            if status in ("canceled",):
                await bot.send_message(chat_id, "❌ Оплата отменена. Можно попробовать ещё раз.")
            return
        if not newly_paid:
            return      # этот платёж уже зачли (двойной опрос) — молчим
        await _activate_paid(bot, chat_id, tenant_id, state)
        await _accrue_and_notify_referral(bot, tenant_id, payment_id)
    except Exception as e:
        log.exception("слежение за платежом %s упало: %s", payment_id, e)


async def _accrue_and_notify_referral(bot, tenant_id: int, payment_id: str) -> None:
    """Начислить рефереру 30% за оплату приведённого клиента и уведомить его."""
    try:
        async with get_session() as s:
            pay = await repo.get_payment_by_external(s, payment_id)
            amount = pay.amount_rub if pay else config.DEFAULT_PLAN_PRICE_RUB
            earned = await repo.accrue_referral(s, tenant_id, payment_id, amount)
            referred = await repo.get_tenant(s, tenant_id)
            referrer_tid = referred.referred_by_tenant_id if referred else None
            referrer = await repo.get_tenant(s, referrer_tid) if referrer_tid else None
        if earned and referrer and referrer.owner_tg_id:
            try:
                await bot.send_message(
                    referrer.owner_tg_id,
                    f"🤝 Ваш приглашённый клиент оплатил подписку!\n"
                    f"Вам начислено <b>{earned} ₽</b> (30%) — к выплате в USDT.\n"
                    f"Всего к выплате смотрите в «🤝 Реферальная программа».")
            except Exception as e:
                log.debug("не уведомил реферера %s: %s", referrer.owner_tg_id, e)
    except Exception as e:
        log.warning("начисление реферала по платежу %s не удалось: %s", payment_id, e)


async def _activate_paid(bot, chat_id: int, tenant_id: int, state: FSMContext | None = None):
    """Включить подписку после успешной оплаты и выдать кабинет (или продлить)."""
    async with get_session() as s:
        await repo.activate_subscription(s, tenant_id, days=config.DEFAULT_PLAN_DAYS)
        t = await repo.get_tenant(s, tenant_id)
        company = t.company_name if t else ""
        has_bot = bool(t and t.client_bot_token_enc)
        uname = t.client_bot_username if t else ""
        if not has_bot:
            await repo.set_tenant_status(s, tenant_id, TenantStatus.provisioning)

    if has_bot:
        # продление: второй бот НЕ создаём, иначе затрём токен работающего кабинета
        days = config.DEFAULT_PLAN_DAYS
        line = ("оплачено. Доступ бессрочный, кабинет уже готов" if days <= 0
                else f"подписка продлена на {days} дн")
        await bot.send_message(
            chat_id, f"✅ Оплата получена — {line}.\nВаш кабинет: @{uname}")
        return
    await bot.send_message(chat_id, "✅ Оплата получена. Создаю ваш бот-кабинет…")

    class _Msg:   # _provision ждёт объект с .answer()
        async def answer(self, text, **kw):
            await bot.send_message(chat_id, text, **kw)

    await _provision(_Msg(), tenant_id, company, state)


@router.callback_query(F.data.startswith("admin_activate:"))
async def cb_admin_activate(cb: CallbackQuery, state: FSMContext):
    if not _is_admin(cb.from_user.id):
        await cb.answer("Только для администратора", show_alert=True)
        return
    tid = int(cb.data.split(":", 1)[1])
    async with get_session() as s:
        t = await repo.get_tenant(s, tid)
        if t is None:
            await cb.answer("Тенант не найден", show_alert=True)
            log.warning("admin_activate: несуществующий тенант %s от tg_id=%s", tid, cb.from_user.id)
            return
        await repo.activate_subscription(s, tid, days=config.DEFAULT_PLAN_DAYS)
        company = t.company_name
        has_bot = bool(t.client_bot_token_enc)
        uname = t.client_bot_username
        if not has_bot:
            await repo.set_tenant_status(s, tid, TenantStatus.provisioning)
    # ВАЖНО: если бот у конторы уже есть — только продлеваем подписку. Повторный
    # провижининг создавал ВТОРОГО бота и ЗАТИРАЛ токен работающего кабинета:
    # клиент терял управление рассылкой после ближайшего рестарта.
    if has_bot:
        days = config.DEFAULT_PLAN_DAYS
        line = ("Доступ бессрочный" if days <= 0
                else f"Подписка продлена на {days} дн")
        await cb.message.answer(
            f"✅ {line}.\nКабинет уже создан: @{uname} — новый бот не нужен."
        )
        await cb.answer()
        return
    await cb.message.answer("✅ Подписка активирована. Создаю клиентского бота…")
    await cb.answer()
    await _provision(cb.message, tid, company, state)


async def _wait_bot_live(tenant_id: int, token: str, attempts: int = 6) -> bool:
    """Гарантируем, что кабинет-бот РЕАЛЬНО поллит, прежде чем звать клиента жать
    /start. Иначе была гонка: клиент открывал бота в те ~10 секунд, пока поллинг
    ещё поднимался, /start повисал в очереди без ответа — «создал бота, тишина».
    Пробуем поднять несколько раз с паузой; True — бот жив и принимает апдейты."""
    from app.tenant.runner import RUNNER
    for _ in range(attempts):
        if await RUNNER.start_tenant_bot(tenant_id, token) and RUNNER.is_bot_live(tenant_id):
            return True
        await asyncio.sleep(2)
    return RUNNER.is_bot_live(tenant_id)


async def _notify_admin_new_bot(bot, tenant_id: int, username: str, source: str,
                                company: str, user) -> None:
    """Сообщить ВЛАДЕЛЬЦУ СЕРВИСА, что зарегистрирован ещё один бот-кабинет.

    Просьба 11.08: «хочу получать уведомление, что бот зареган» и видеть расход
    лимита. У Telegram-аккаунта только 20 ботов, и создаём мы их с номера
    владельца — если слоты кончатся, подключение новых клиентов встанет, а
    узнать об этом постфактум из упавшего провижининга поздно.
    Токен клиента в уведомление НЕ кладём: он ничем не поможет, а рассылать
    чужие секреты по чатам незачем.

    🔴 РАЗБОР 18.08 («уведомление должно приходить мне в главном боте»).
    Уведомление молча не доходило при создании кабинета ПОСЛЕ ОПЛАТЫ — самом
    частом боевом пути. Причина: _provision зовёт нас как
    `_notify_admin_new_bot(msg.bot, ..., msg.from_user)`, а на платёжном пути
    вместо Message приходит заглушка `_Msg` с одним лишь .answer() — ни .bot,
    ни .from_user у неё нет. Вылетал AttributeError, причём ДО сообщения
    клиенту «Готово, ваш кабинет @...»: то есть терялось и уведомление
    владельцу, и подтверждение клиенту.

    Поэтому теперь:
      • адресат и способ доставки — те же, что у суточной сводки контактов
        (см. manager._dm_service_owner): ГЛАВНЫЙ бот через get_main_bot() и
        ПЕРВЫЙ из ADMIN_TG_IDS. Владелец просил «только мне и только в главном
        боте» — прилетать это должно всегда в один и тот же чат, независимо
        от того, из какого бота шла регистрация;
      • bot из аргументов остаётся запасным вариантом, если главный не поднят;
      • отсутствующие .bot/.from_user больше не роняют вызов — все обращения
        к ним защищены у вызывающей стороны (см. _provision).
    """
    if not config.ADMIN_TG_IDS:
        return
    async with get_session() as s:
        st = await repo.admin_bot_stats(s)
    who = ""
    if user is not None:
        nm = " ".join(x for x in [getattr(user, "first_name", ""),
                                  getattr(user, "last_name", "")] if x).strip()
        un = f" @{user.username}" if getattr(user, "username", None) else ""
        who = f"\nКлиент: {_esc(nm)}{_esc(un)} (id {user.id})"
    if source == "botfather":
        origin = "создали мы через BotFather — <b>минус один слот</b>"
        left = (f"\n\n📦 Слотов BotFather: <b>{st['left']}</b> из {st['limit']} "
                f"(занято {st['ours']})")
        if st["left"] <= 3:
            left += ("\n⚠️ Слоты заканчиваются. Дальше — просить клиентов "
                     "присылать токен своего бота или заводить второй "
                     "Telegram-аккаунт под провижининг.")
    else:
        origin = "клиент принёс токен своего бота — <b>лимит не тронут</b>"
        left = f"\n\n📦 Слотов BotFather: <b>{st['left']}</b> из {st['limit']} (не изменилось)"
    text = (f"🤖 <b>Зарегистрирован бот-кабинет</b>\n\n"
            f"@{_esc(username)} — {_esc(company) or 'без названия'} (контора #{tenant_id})\n"
            f"Источник: {origin}{who}"
            f"\n\nВсего кабинетов с ботом: <b>{st['total']}</b> · за сутки: <b>{st['today']}</b>"
            f"{left}")
    # ПЕРВЫЙ админ и ГЛАВНЫЙ бот — тот же адресат, что у сводки контактов.
    admin_id = sorted(config.ADMIN_TG_IDS)[0]
    sender = get_main_bot() or bot          # главный поднят не всегда (тесты, ранний старт)          # главный поднят не всегда (тесты, ранний старт)
    if sender is None:
        log.warning("уведомление о новом боте не отправлено: главный бот не поднят")
        return
    try:
        await sender.send_message(admin_id, text)
    except Exception as e:
        log.warning("уведомление админу %s о новом боте не ушло: %s", admin_id, e)


async def _provision(msg: Message, tenant_id: int, company: str, state: FSMContext):
    """Создать клиентского бота и запустить его в runner'е."""
    res = await botfather.create_bot_via_botfather(company, tenant_id)
    if res.ok:
        async with get_session() as s:
            await repo.set_client_bot(s, tenant_id, res.token, res.username,
                                      source="botfather")
        # getattr, а не msg.bot/msg.from_user напрямую: на платёжном пути сюда
        # приходит заглушка _Msg с одним .answer() — прямое обращение роняло
        # провижининг AttributeError'ом ещё ДО ответа клиенту (разбор 18.08,
        # см. докстроку _notify_admin_new_bot). Уведомление владельцу — вещь
        # второстепенная и не вправе ломать выдачу кабинета, поэтому оно ещё и
        # завёрнуто в try.
        try:
            await _notify_admin_new_bot(
                getattr(msg, "bot", None), tenant_id, res.username, "botfather",
                company, getattr(msg, "from_user", None))
        except Exception as e:
            log.warning("уведомление о новом боте не ушло (провижининг продолжаем): %s", e)
        live = await _wait_bot_live(tenant_id, res.token)
        if live:
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                text="▶️ Открыть кабинет", url=f"https://t.me/{res.username}?start=go")]])
            await msg.answer(
                f"🎉 Готово! Ваш личный бот-кабинет: @{res.username}\n"
                f"Нажмите кнопку ниже (или откройте бота и нажмите /start) — там "
                f"подключите аккаунты и настроите рассылку.",
                reply_markup=kb,
            )
        else:
            # Бот создан и привязан, но поллинг пока не встал (сеть/Telegram). Не
            # врём «Готово»: самопроверка движка поднимет его в течение минуты.
            await msg.answer(
                f"✅ Кабинет @{res.username} создан и привязан. Поднимаю бота — это "
                f"займёт до минуты.\nЕсли на первый /start он промолчит, подождите "
                f"минуту и нажмите /start ещё раз: бот включится автоматически."
            )
    else:
        # Фолбэк: ручная вставка токена (клиент сам создаёт бота в @BotFather).
        # Без state этот путь ронял AttributeError, и клиент, оплативший подписку,
        # оставался с «Создаю ваш бот-кабинет…» навсегда: сообщение падало в
        # логи, повторных попыток не было. Такое случается при перезапуске
        # процесса в момент оплаты (resume_pending_payments вызывает всё это без
        # FSM-контекста).
        if state is not None:
            await state.set_state(Onboard.paste_token)
            await state.update_data(tenant_id=tenant_id)
            await msg.answer(
                f"Автосоздание недоступно ({res.error}).\n\n"
                "Сделаем вручную за 30 секунд:\n"
                "1) Откройте @BotFather → /newbot\n"
                "2) Придумайте имя и username (оканчивается на <code>bot</code>)\n"
                "3) Скопируйте выданный <b>токен</b> и пришлите его сюда одним сообщением."
            )
        else:
            await msg.answer(
                f"⚠️ Автосоздание кабинета сорвалось ({res.error}), а сообщение с оплатой "
                "успело потеряться при перезапуске сервиса. Ваша подписка активна.\n\n"
                "Чтобы получить кабинет:\n"
                "1) Откройте @BotFather → /newbot и создайте бота (username должен "
                "оканчиваться на <code>bot</code>).\n"
                "2) Пришлите выданный токен в главном боте командой:\n"
                "   <code>/token &lt;тут ваш токен&gt;</code>"
            )


@router.message(Command("token"), F.text)
async def cmd_token(msg: Message, state: FSMContext):
    """Ручной ввод токена вне онбординга — на случай, когда FSM-состояние потерялось
    (клиент оплатил в момент перезапуска сервиса), а автосоздание бота не сработало.
    Без этой команды у оплатившего клиента не было способа выйти из тупика."""
    from app import repo as _r
    parts = (msg.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await msg.answer("Использование: <code>/token &lt;токен_от_BotFather&gt;</code>")
        return
    token = parts[1].strip()
    if not botfather.TOKEN_RE.search(token):
        await msg.answer("Это не похоже на токен бота. Пришлите строку вида "
                          "<code>123456:AA…</code>")
        return
    # Привязываем к самой свежей конторе БЕЗ бота (у пользователя их может быть
    # несколько). Если все уже с ботами — предлагаем оформить ещё одну.
    async with get_session() as s:
        t = await _r.latest_botless_tenant(s, msg.from_user.id)
        has_any = bool(await _r.list_tenants_by_owner(s, msg.from_user.id))
    if t is None:
        if has_any:
            await msg.answer("Все ваши кабинеты уже с ботами. Чтобы создать ещё одного "
                              "бота рассылки — «➕ Создать ещё бота рассылки» (/start).")
        else:
            await msg.answer("Сначала оформите подключение — «🚀 Оформить подключение».")
        return
    if t.client_bot_token_enc:   # поле модели — *_enc; client_bot_token не существует
        await msg.answer(f"Кабинет уже подключён: @{t.client_bot_username}. "
                          "Замена токена не нужна.")
        return
    await state.set_state(Onboard.paste_token)
    await state.update_data(tenant_id=t.id)
    await got_token(msg.model_copy(update={"text": token}), state)


@router.message(Onboard.paste_token, F.text)
async def got_token(msg: Message, state: FSMContext):
    token = msg.text.strip()
    if not botfather.TOKEN_RE.search(token):
        await msg.answer("Это не похоже на токен бота. Пришлите строку вида <code>123456:AA…</code>")
        return
    data = await state.get_data()
    tid = data.get("tenant_id")
    await state.clear()
    # получим username бота по токену
    from aiogram import Bot as _B
    username = ""
    try:
        _tmp = _B(token)
        me = await _tmp.get_me()
        username = me.username or ""
        await _tmp.session.close()
    except Exception as e:
        await msg.answer(f"Токен не проходит проверку: {e}\nПроверьте и пришлите снова.")
        await state.set_state(Onboard.paste_token)
        await state.update_data(tenant_id=tid)
        return
    async with get_session() as s:
        await repo.set_client_bot(s, tid, token, username, source="manual")
        _t = await repo.get_tenant(s, tid)
        _company = (_t.company_name if _t else "") or ""
    # Тот же приём, что и на автосоздании: уведомление владельцу не должно
    # мешать клиенту получить свой кабинет (разбор 18.08).
    try:
        await _notify_admin_new_bot(
            getattr(msg, "bot", None), tid, username, "manual", _company,
            getattr(msg, "from_user", None))
    except Exception as e:
        log.warning("уведомление о новом боте не ушло (привязку продолжаем): %s", e)
    if await _wait_bot_live(tid, token):
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="▶️ Открыть кабинет", url=f"https://t.me/{username}?start=go")]])
        await msg.answer(f"🎉 Готово! Ваш бот-кабинет: @{username}\nНажмите кнопку ниже "
                         f"(или откройте бота и нажмите /start).", reply_markup=kb)
    else:
        await msg.answer(f"✅ Кабинет @{username} привязан. Поднимаю бота — до минуты.\n"
                         f"Если на первый /start промолчит — подождите минуту и нажмите "
                         f"/start ещё раз, он включится сам.")


@router.message(F.text)
async def catch_pasted_token(msg: Message, state: FSMContext):
    """ПОСЛЕДНИЙ обработчик: ловит токен, ВСТАВЛЕННЫЙ без команды `/token` и без
    активного диалога. Раньше в этом случае токен уходил в никуда — клиент видел,
    что бот «молчит», хотя просто некому было принять сообщение. Если это похоже на
    токен бота и у пользователя есть кабинет без бота — привязываем.
    """
    # ⚠️ ИДЁТ ДИАЛОГ — ПРОПУСКАЕМ СООБЩЕНИЕ ДАЛЬШЕ, а не просто выходим.
    # aiogram проверяет обработчики в порядке регистрации, а этот объявлен ВЫШЕ
    # шагов подключения своих аккаунтов (MyAcc.phone/code/twofa). Он матчится по
    # голому F.text, то есть на ЛЮБОЙ текст — и раз сматчился, обработка на нём
    # и заканчивается.
    #
    # 🔴 РАЗБОР 17.08. Здесь стоял обычный `return`, и это была ошибка: в aiogram 3
    # `return` НЕ передаёт апдейт следующему обработчику — он просто завершает
    # этот, а сообщение считается обработанным и молча пропадает. Проверка
    # состояния выглядела как защита, но не защищала: коды подтверждения,
    # введённые в диалоге MyAcc.code, съедались здесь, до своего обработчика
    # (строка ~1477) не доходили и терялись без единой строки в логе — в логе
    # оставалось только «Update ... is handled. Duration 0 ms».
    # Так были потеряны реальные попытки входа владельца 17.08: код Telegram
    # 59971, коды MAX 264763 и 656481 — человек вводил код и не получал ничего.
    # Пропустить апдейт дальше по цепочке можно ТОЛЬКО через SkipHandler.
    if await state.get_state() is not None:
        raise SkipHandler()
    text = (msg.text or "").strip()
    if not botfather.TOKEN_RE.search(text):
        # не токен — мягкая подсказка, без спама
        await msg.answer("Не понял команду. Нажмите /start, чтобы открыть меню.")
        return
    async with get_session() as s:
        t = await repo.latest_botless_tenant(s, msg.from_user.id)
        has_any = bool(await repo.list_tenants_by_owner(s, msg.from_user.id))
    if t is None:
        if has_any:
            await msg.answer("Похоже на токен бота, но все ваши кабинеты уже с ботами. "
                             "Создать ещё — «➕ Создать ещё бота рассылки» (/start).")
        else:
            await msg.answer("Похоже на токен бота, но у вас ещё нет кабинета. Сначала "
                             "«🚀 Оформить подключение» (/start), потом пришлите токен.")
        return
    await state.set_state(Onboard.paste_token)
    await state.update_data(tenant_id=t.id)
    await got_token(msg.model_copy(update={"text": text}), state)


async def resume_pending_payments(bot) -> int:
    """Дослеживать платежи, оставшиеся незакрытыми после перезапуска.

    Клиент мог оплатить ровно в момент рестарта (супервизор перезапускает процесс) —
    без этого его деньги ушли бы, а подписка не включилась.
    """
    from app.payments import is_configured
    if not is_configured():
        return 0
    async with get_session() as s:
        rows = await repo.pending_payments(s)
        pend = [(p.external_id, p.tenant_id) for p in rows if p.external_id]
        owners = {}
        for _, tid in pend:
            t = await repo.get_tenant(s, tid)
            if t:
                owners[tid] = int(t.owner_tg_id)
    for ext_id, tid in pend:
        chat_id = owners.get(tid)
        if chat_id:
            asyncio.create_task(_watch_payment(bot, chat_id, tid, ext_id))
    if pend:
        log.info("дослеживаю незавершённых платежей: %d", len(pend))
    return len(pend)


# ══════════════ ЛИЧНАЯ ПАНЕЛЬ ЛИДОВ (только владелец сервиса) ══════════════
# Просьба 10.08: «в главном боте кнопку выгрузки лидов и подключения аккаунтов,
# но только для меня». Гейт — ADMIN_TG_IDS (там ровно один человек).
#
# Почему панель именно здесь, а не в кабинете: кабинет обслуживает ОДНУ контору,
# а владелец сервиса ведёт их несколько, и лиды у него разбросаны по разным.
# Здесь он видит их все разом.

async def _render_leads_panel(target, uid: int, edit: bool = False):
    """edit=True — переписать УЖЕ ОТПРАВЛЕННОЕ сообщение вместо нового.

    Иначе в чате копятся копии панели, и у каждой свои кнопки с зафиксированным
    состоянием: нажатие из старой копии выполняет действие, актуальное на момент
    её отрисовки (разбор 18.08 — «включить» из старой панели фактически
    выключало рассылку)."""
    from app.models import Tenant
    from sqlalchemy import select as _select
    async with get_session() as s:
        rows = (await s.execute(_select(Tenant))).scalars().all()
        data = []
        total = 0
        for t in rows:
            leads = await repo.list_max_leads(s, t.id)
            if not leads:
                continue
            by_pf = await repo.count_leads_by_platform(s, t.id)
            unc = sum(1 for l in leads if l.contacted_at is None)
            # Состояние тумблера показываем В САМОЙ панели: иначе владелец
            # видит кнопку «Разослать», жмёт — и получает «outreach отключён»
            # без понятного способа включить (разбор 18.08).
            on = await repo.is_lead_outreach_enabled(s, t.id)
            data.append({"id": t.id, "name": t.company_name or f"контора {t.id}",
                         "n": len(leads), "unc": unc, "pf": by_pf, "off": not on})
            total += len(leads)
    titles = {"max": "MAX", "telegram": "Telegram", "whatsapp": "WhatsApp"}
    if not data:
        await target.answer(
            "👥 <b>База контактов пуста.</b>\n\n"
            "Бот собирает её сам раз в сутки из рабочих чатов всех подключённых "
            "аккаунтов — по MAX, Telegram и WhatsApp.",
            reply_markup=_kb([[("⬅️ В меню", "reg_menu")]]))
        return
    total_unc = sum(d["unc"] for d in data)
    lines = [f"👥 <b>Контакты — всего {total}</b>"]
    lines.append(f"Не писали ещё: <b>{total_unc}</b>\n" if total_unc else "")
    kb = []
    for d in data:
        pf = " · ".join(f"{titles.get(k, k)} {v}" for k, v in sorted(d["pf"].items()))
        # Статус пишем ТОЛЬКО когда рассылка на паузе — иначе это лишняя
        # строка в и без того плотной панели (замечание владельца 18.08
        # «слишком много кнопок»). Включённое состояние — норма, о нём
        # сообщать незачем.
        lines.append(f"<b>{_esc(d['name'])}</b>\n"
                     f"   {d['n']} контактов ({pf})\n"
                     f"   не писали: {d['unc']}"
                     + ("\n   ⏸ на паузе" if d["off"] else ""))
    # ДВЕ КНОПКИ, А НЕ ДВАДЦАТЬ (требование владельца 18.08).
    # Было: у КАЖДОЙ конторы своя «Выгрузить» + своя «Разослать» (+ иногда
    # «Остановить») — на четырёх конторах это больше десятка кнопок, и среди
    # них терялось главное. Владелец: «просто всех лидов нужно выгрузить сразу
    # одной кнопкой и всем одной кнопкой разослать». Разбивку по конторам
    # оставляем ТЕКСТОМ выше — она информативна, а действий ровно два.
    kb.append([("📨 Разослать ВСЕМ" + (f" ({total_unc})" if total_unc else ""),
                "leadsend:all")])
    kb.append([("📄 Выгрузить ВСЕХ одним файлом", "leadcsv:all")])
    if any(not d["off"] for d in data):
        kb.append([("⏸ Остановить рассылку", "leadtoggle:off:all")])
    kb.append([("📱 Подключить аккаунт", "leadacc")])
    kb.append([("⬅️ В меню", "reg_menu")])
    lines.append("\n<i>Собирается автоматически раз в сутки. Рассылка идёт "
                 "только по вашей кнопке.</i>")
    text_out = "\n".join(lines)
    markup = _kb(kb)
    if edit:
        try:
            await target.edit_text(text_out, reply_markup=markup)
            return
        except Exception as e:
            # Telegram отклоняет правку, если текст не изменился, а также у
            # слишком старых сообщений. Это не повод терять ответ — падаем на
            # обычную отправку.
            log.debug("панель контактов: правка на месте не удалась (%s)", e)
    await target.answer(text_out, reply_markup=markup)


@router.message(Command("leads"))
async def cmd_leads(msg: Message):
    if not _is_admin(msg.from_user.id):
        return                      # посторонним команды как будто не существует
    await _render_leads_panel(msg, msg.from_user.id)


@router.callback_query(F.data == "leads_panel")
async def cb_leads_panel(cb: CallbackQuery):
    if not _is_admin(cb.from_user.id):
        await cb.answer("Недоступно", show_alert=True)
        return
    await cb.answer()
    await _render_leads_panel(cb.message, cb.from_user.id)


@router.callback_query(F.data.startswith("leadcsv:"))
async def cb_leads_csv(cb: CallbackQuery):
    if not _is_admin(cb.from_user.id):
        await cb.answer("Недоступно", show_alert=True)
        return
    arg = cb.data.split(":", 1)[1]
    await cb.answer("Готовлю таблицу…")
    from app.models import Tenant
    from sqlalchemy import select as _select
    async with get_session() as s:
        if arg == "all":
            tenants = (await s.execute(_select(Tenant))).scalars().all()
            leads = []
            for t in tenants:
                leads += await repo.list_max_leads(s, t.id)
            name = "kontakty_vse.xlsx"
        else:
            try:
                tid = int(arg)
            except ValueError:
                await cb.message.answer("Не понял, по какой компании.")
                return
            leads = await repo.list_max_leads(s, tid)
            name = f"kontakty_{tid}.xlsx"
    if not leads:
        await cb.message.answer("По этой компании контактов пока нет.")
        return
    from aiogram.types import BufferedInputFile
    data = repo.leads_to_xlsx(leads)
    await cb.message.answer_document(
        BufferedInputFile(data, name),
        caption=f"📄 Контактов: {len(leads)}. Открывается в Excel и Google Таблицах.")


class MyAcc(StatesGroup):
    """Подключение СВОИХ рассылочных аккаунтов прямо в главном боте."""
    phone = State()
    code = State()
    twofa = State()


_PLATFORM_RU = {"max": "MAX", "telegram": "Telegram", "whatsapp": "WhatsApp"}


async def _render_my_accounts(target, uid: int):
    """Три моих номера, с которых уходит реклама продукта. Никаких контор."""
    from app.models import Platform as P
    from app.engine.manager import ENGINE
    lines = ["📱 <b>Мои аккаунты для рассылки</b>\n",
             "С этих номеров уходит предложение нашего продукта собранным "
             "контактам. Чужие конторы тут ни при чём — только ваши номера.\n"]
    kb = []
    async with get_session() as s:
        for pf in ("max", "telegram", "whatsapp"):
            name = _PLATFORM_RU[pf]
            acc = await repo.get_lead_sender(s, P(pf))
            if acc is None:
                lines.append(f"<b>{name}</b> — не подключён")
                kb.append([(f"➕ Подключить {name}", f"myacc:{pf}")])
                continue
            live = ENGINE.account_live(acc.id, P(pf))
            mark = "🟢 в сети — можно рассылать" if live else "🔴 не в сети"
            lines.append(f"<b>{name}</b> — {_esc(acc.phone)} · {mark}")
            if live:
                kb.append([(f"🔁 Сменить номер {name}", f"myacc:{pf}")])
            else:
                # Аккаунт уже заведён — повторная ПРИВЯЗКА не нужна и вредна
                # (на номер приходится одно связанное устройство). Нужен вход.
                kb.append([(f"🔑 Войти в {name}", f"myaccin:{acc.id}:{pf}")])
    kb.append([("⬅️ К контактам", "leads_panel")])
    await target.answer("\n".join(lines), reply_markup=_kb(kb))


@router.callback_query(F.data == "leadacc")
async def cb_leads_accounts(cb: CallbackQuery):
    if not _is_admin(cb.from_user.id):
        await cb.answer("Недоступно", show_alert=True)
        return
    await cb.answer()
    await _render_my_accounts(cb.message, cb.from_user.id)


@router.callback_query(F.data.startswith("myacc:"))
async def cb_my_account_start(cb: CallbackQuery, state: FSMContext):
    if not _is_admin(cb.from_user.id):
        await cb.answer("Недоступно", show_alert=True)
        return
    pf = cb.data.split(":", 1)[1]
    if pf not in _PLATFORM_RU:
        await cb.answer("Неизвестный мессенджер", show_alert=True)
        return
    await state.clear()
    await state.set_state(MyAcc.phone)
    await state.update_data(platform=pf)
    await cb.answer()
    from aiogram.types import ReplyKeyboardMarkup, KeyboardButton
    # Кнопка «Поделиться номером» отдаёт номер того аккаунта, под которым человек
    # сидит в ЭТОМ Telegram. Для MAX и WhatsApp это чаще всего тот же номер, для
    # Telegram — он и есть нужный. Ручной ввод оставляем: номера могут быть разные.
    share = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📲 Поделиться моим номером", request_contact=True)]],
        resize_keyboard=True, one_time_keyboard=True)
    await cb.message.answer(
        f"📱 Подключаем <b>{_PLATFORM_RU[pf]}</b>.\n\n"
        "Нажмите кнопку внизу — или пришлите номер сообщением, "
        "например <code>+7 905 553-55-55</code>.",
        reply_markup=share)
    await cb.message.answer("Если передумали:",
                            reply_markup=_kb([[("⬅️ Отмена", "leadacc")]]))


@router.message(MyAcc.phone, F.contact)
async def my_account_contact(msg: Message, state: FSMContext):
    """Номер пришёл кнопкой «Поделиться» — самый частый и самый безошибочный путь."""
    if not _is_admin(msg.from_user.id):
        return
    from aiogram.types import ReplyKeyboardRemove
    await msg.answer("Принял номер.", reply_markup=ReplyKeyboardRemove())
    await _my_account_use_phone(msg, state, msg.contact.phone_number)


@router.message(MyAcc.phone, F.text)
async def my_account_phone(msg: Message, state: FSMContext):
    if not _is_admin(msg.from_user.id):
        return
    await _my_account_use_phone(msg, state, msg.text or "")


async def _my_account_use_phone(msg: Message, state: FSMContext, raw_phone: str):
    digits = "".join(c for c in (raw_phone or "") if c.isdigit())
    if len(digits) < 10:
        await msg.answer("Не похоже на номер. Пришлите ещё раз, например "
                         "<code>+7 905 553-55-55</code>.")
        return
    phone = "+" + ("7" + digits[-10:] if len(digits) >= 10 else digits)
    data = await state.get_data()
    pf = data.get("platform", "max")
    from app.models import Platform as P, AccountStatus
    from app.engine.manager import ENGINE

    # НОМЕР УЖЕ В СИСТЕМЕ — берём его, а не требуем привязать заново.
    # В мессенджере на номер приходится ОДНО связанное устройство: вторая
    # привязка того же номера выбила бы первую и сломала работающую рассылку
    # заявок. Поэтому просто помечаем существующий аккаунт как рассылочный.
    async with get_session() as s:
        existing = await repo.find_account_by_phone(s, P(pf), phone)
        if existing is not None:
            aid, owner_tid = existing.id, existing.tenant_id
            await repo.set_lead_sender(s, P(pf), aid)
            owner_t = await repo.get_tenant(s, owner_tid)
            owner_name = (owner_t.company_name if owner_t else "") or ""
    if existing is not None:
        live = ENGINE.account_live(aid, P(pf))
        await state.clear()
        where = f" (уже подключён в «{_esc(owner_name)}»)" if owner_name else ""
        if live:
            await msg.answer(
                f"✅ <b>{_PLATFORM_RU[pf]} готов.</b> Номер {_esc(phone)}{where} "
                f"в сети — рассылка контактам пойдёт с него.\n\n"
                "Повторно привязывать ничего не нужно: на номер приходится одно "
                "связанное устройство, и вторая привязка выбила бы первую.",
                reply_markup=_kb([[("📱 Мои аккаунты", "leadacc")],
                                  [("👥 К контактам", "leads_panel")]]))
            return
        await msg.answer(
            f"📌 Номер {_esc(phone)}{where} закреплён за рассылкой, но <b>сейчас "
            f"не в сети</b> — сессия потеряна.\n\n"
            "Нужно войти заново. Нажмите «Войти», и я запрошу код.",
            reply_markup=_kb([[("🔑 Войти в этот номер", f"myaccin:{aid}:{pf}")],
                              [("⬅️ Назад", "leadacc")]]))
        return

    # Номера в системе нет — заводим его в служебной конторе владельца сервиса.
    async with get_session() as s:
        t = await repo.get_or_create_service_tenant(s, msg.from_user.id)
        tid = t.id
        acc = await repo.add_account(s, tid, P(pf), phone)
        aid = acc.id
        await repo.set_lead_sender(s, P(pf), aid)
    await state.update_data(account_id=aid, phone=phone)

    await _my_account_request_code(msg, state, tid, aid, phone, pf)


async def _my_account_request_code(msg, state: FSMContext, tid: int, aid: int,
                                   phone: str, pf: str):
    """Запросить вход для аккаунта. Одна функция на два пути: новый номер и
    повторный вход в уже заведённый (сессия потеряна) — иначе логика входа
    разъехалась бы по двум копиям."""
    from app.engine.manager import ENGINE
    await state.update_data(platform=pf, account_id=aid, phone=phone)

    if pf == "whatsapp":
        await state.clear()
        wait = await msg.answer("📷 Запрашиваю QR-код у WhatsApp…")
        try:
            res = await ENGINE.wa_begin_login(tid, aid, phone, mode="qr")
        except Exception as e:
            await wait.edit_text(f"Не удалось начать привязку: {_esc(str(e))}")
            return
        qr = (res or {}).get("qr", "")
        if not qr:
            await wait.edit_text(
                "WhatsApp не отдал QR. Попробуйте ещё раз через минуту.",
                reply_markup=_kb([[("🔄 Ещё раз", "myacc:whatsapp")],
                                  [("⬅️ Назад", "leadacc")]]))
            return
        from aiogram.types import BufferedInputFile
        from app.tenant.client_bot import _qr_png
        await wait.delete()
        await msg.answer_photo(
            BufferedInputFile(_qr_png(qr), "wa_qr.png"),
            caption="📷 <b>Отсканируйте этот QR</b>\n\n"
                    "WhatsApp → Настройки → <b>Связанные устройства</b> → "
                    "«Привязать устройство» → наведите камеру.\n\n"
                    "После сканирования нажмите «Проверить».",
            reply_markup=_kb([[("✅ Проверить", f"myaccchk:{aid}")],
                              [("⬅️ Назад", "leadacc")]]))
        return

    if pf == "max":
        from app.engine import max_adapter as mx
        wait = await msg.answer("📩 Запрашиваю код у MAX…")
        try:
            # is_source=False: этот номер нужен ТОЛЬКО чтобы писать контактам о
            # продукте. Слушателем заявок он не становится — иначе чужие заявки
            # из его чатов попали бы в рассылку конторы.
            step, err = await ENGINE.max_begin_login(tid, aid, phone, is_source=False)
        except Exception as e:
            await state.clear()
            await wait.edit_text(f"Не удалось начать вход: {_esc(str(e))}")
            return
        if step == mx.LoginStep.NEED_CODE:
            await state.set_state(MyAcc.code)
            await wait.edit_text("📩 MAX отправил код на этот номер. Пришлите его сюда.")
        elif step == mx.LoginStep.DONE:
            await state.clear()
            await wait.delete()
            await _finish_my_login(msg, tid, aid, "MAX")
        else:
            await state.clear()
            await wait.edit_text(f"Не удалось: {_esc(mx.humanize_error(err))}",
                                 reply_markup=_kb([[("⬅️ Назад", "leadacc")]]))
        return

    # Telegram — по коду, с QR сразу рядом как запасной вариант. Раньше QR
    # тут не предлагали вовсе («код проще») — но Telegram РЕГУЛЯРНО аннулирует
    # код, набранный в любом своём чате (см. комментарий у begin_qr_login), и
    # 17.08 это привело к тупику: код не проходил, а повторный ввод бил в уже
    # мёртвый контекст логина. У QR кода вообще нет — аннулировать нечего.
    from app.engine import telegram_adapter as tg
    wait = await msg.answer("📩 Запрашиваю код у Telegram…")
    res = await tg.begin_login(aid, phone)
    if res.step == tg.LoginStep.NEED_CODE:
        await state.set_state(MyAcc.code)
        await wait.edit_text(
            "📩 Telegram прислал код.\n\n"
            "Вводите его <b>с пробелами между цифр</b> (<code>1 2 3 4 5</code>) — "
            "иначе Telegram посчитает, что код «засветился» в чате, и аннулирует его.\n\n"
            "Или сразу войдите по QR — надёжнее, кода там нет вовсе:",
            reply_markup=_kb([[("🔲 Войти по QR", f"myaccqr:{aid}")]]))
    else:
        await state.clear()
        await wait.edit_text(f"Не удалось: {_esc(res.error)}",
                             reply_markup=_kb([[("⬅️ Назад", "leadacc")]]))


@router.message(MyAcc.code, F.text)
async def my_account_code(msg: Message, state: FSMContext):
    if not _is_admin(msg.from_user.id):
        return
    code = "".join(c for c in (msg.text or "") if c.isdigit())
    data = await state.get_data()
    aid, pf = data.get("account_id"), data.get("platform", "max")
    try:
        await msg.delete()          # прячем код из чата
    except Exception:
        pass
    async with get_session() as s:
        tid = await repo.get_service_tenant_id(s)

    if pf == "max":
        from app.engine.manager import ENGINE
        from app.engine import max_adapter as mx
        step, err = await ENGINE.max_submit_code(aid, code)
        if step == mx.LoginStep.NEED_2FA:
            await state.set_state(MyAcc.twofa)
            await msg.answer("На аккаунте включён <b>облачный пароль</b>. Пришлите его.")
        elif step == mx.LoginStep.DONE:
            await state.clear()
            await _finish_my_login(msg, tid, aid, "MAX")
        else:
            await msg.answer(f"{_esc(mx.humanize_error(err))}\n\nВведите код ещё раз.")
        return

    from app.engine import telegram_adapter as tg
    from app.tenant.client_bot import _tg_session_lost, _tg_code_expired
    res = await tg.submit_code(aid, code)
    if res.step == tg.LoginStep.NEED_2FA:
        await state.set_state(MyAcc.twofa)
        await msg.answer("На аккаунте включён <b>облачный пароль (2FA)</b>. Пришлите его.")
    elif res.step == tg.LoginStep.DONE:
        await state.clear()
        async with get_session() as s:
            await repo.set_account_secret(s, aid, session=res.session)
        await _finish_my_login(msg, tid, aid, "Telegram")
    elif _tg_session_lost(res.error):
        # ТУПИК 17.08 (тот же баг, что чинили в client_bot.py 07.08, но фикс
        # тогда не перенесли сюда): контекст входа на стороне адаптера уже
        # уничтожен ("сессия логина истекла, начните заново") — повторный ввод
        # кода в этом же экране никогда не сработает, дальше слать некуда.
        # Раньше здесь был общий else, отвечавший «введите код ещё раз» —
        # человек вводил код по кругу с одним и тем же результатом.
        await state.clear()
        await msg.answer(
            "⌛ Сессия входа истекла — Telegram закрыл её, пока вводился код.\n\n"
            "Это нормально, просто начните заново. Совет: код приходит в сам "
            "Telegram, и если ввести его цифрами подряд, Telegram посчитает, "
            "что код «засветился», и аннулирует его — вводите <b>с пробелами "
            "между цифр</b> (<code>1 2 3 4 5</code>).",
            reply_markup=_kb([[("🔄 Подключить заново", f"myacc:{pf}")],
                              [("⬅️ Назад", "leadacc")]]))
    elif _tg_code_expired(res.error):
        # Аннулирован сам код (сессия входа жива) — переотправляем НОВЫЙ, не
        # начиная с номера заново.
        again = await tg.resend_code(aid)
        if again.step == tg.LoginStep.NEED_CODE:
            await msg.answer(
                "⚠️ Код истёк или аннулирован. Отправил <b>новый</b> код в Telegram.\n"
                "Введите его <b>сразу</b> и обязательно <b>с пробелами между цифр</b> "
                "(<code>1 2 3 4 5</code>) — иначе Telegram снова его аннулирует.")
        else:
            await state.clear()
            await msg.answer(f"Не удалось переотправить код: {_esc(again.error)}.\n\n"
                             "Начните подключение заново.",
                             reply_markup=_kb([[("🔄 Подключить заново", f"myacc:{pf}")],
                                               [("⬅️ Назад", "leadacc")]]))
    else:
        # Счётчик попыток — раньше при непонятной ошибке код можно было вводить
        # бесконечно. После третьей — предлагаем QR: там кода вообще нет,
        # аннулировать нечего.
        attempts = int(data.get("code_attempts", 0)) + 1
        if attempts >= 3:
            await state.clear()
            await msg.answer(
                f"❌ Код не принят три раза подряд: {_esc(res.error)}\n\n"
                "Попробуйте QR — это надёжнее, код никуда не отправляется и "
                "Telegram его не аннулирует.",
                reply_markup=_kb([[("🔲 Войти по QR", f"myaccqr:{aid}")],
                                  [("🔄 Подключить заново", f"myacc:{pf}")],
                                  [("⬅️ Назад", "leadacc")]]))
            return
        await state.update_data(code_attempts=attempts)
        await state.set_state(MyAcc.code)
        await msg.answer(f"Не принят: {_esc(res.error)} (попытка {attempts} из 3).\n"
                         "Введите код ещё раз — <b>с пробелами между цифр</b>.")


@router.message(MyAcc.twofa, F.text)
async def my_account_2fa(msg: Message, state: FSMContext):
    if not _is_admin(msg.from_user.id):
        return
    password = (msg.text or "").strip()
    data = await state.get_data()
    aid, pf = data.get("account_id"), data.get("platform", "max")
    try:
        await msg.delete()          # прячем пароль из чата
    except Exception:
        pass
    async with get_session() as s:
        tid = await repo.get_service_tenant_id(s)

    if pf == "max":
        from app.engine.manager import ENGINE
        from app.engine import max_adapter as mx
        step, err = await ENGINE.max_submit_password(aid, password)
        if step == mx.LoginStep.DONE:
            await state.clear()
            await _finish_my_login(msg, tid, aid, "MAX")
        else:
            await msg.answer(f"Пароль не подошёл: {_esc(err)}")
        return

    from app.engine import telegram_adapter as tg
    res = await tg.submit_password(aid, password)
    if res.step == tg.LoginStep.DONE:
        await state.clear()
        async with get_session() as s:
            await repo.set_account_secret(s, aid, session=res.session,
                                          cloud_password=password)
        await _finish_my_login(msg, tid, aid, "Telegram")
    else:
        await state.clear()
        await msg.answer(f"Не вышло: {_esc(res.error)}",
                         reply_markup=_kb([[("⬅️ Назад", "leadacc")]]))


_MYACC_QR_TASKS: dict[int, asyncio.Task] = {}


@router.callback_query(F.data.startswith("myaccqr:"))
async def cb_my_account_qr(cb: CallbackQuery, state: FSMContext):
    """QR-вход для СВОЕГО Telegram-номера — предложен как выход из тупика
    17.08 (см. my_account_code): у QR кода вообще нет, поэтому Telegram
    нечего аннулировать «за утечку в чат»."""
    if not _is_admin(cb.from_user.id):
        await cb.answer("Недоступно", show_alert=True)
        return
    try:
        aid = int(cb.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await cb.answer()
        return
    await state.clear()
    await cb.answer("Готовлю QR…")
    from app.engine import telegram_adapter as tg
    res = await tg.begin_qr_login(aid)
    if res.step != tg.LoginStep.NEED_SCAN:
        await cb.message.answer(f"Не удалось подготовить QR-вход: {_esc(res.error)}",
                                reply_markup=_kb([[("⬅️ Назад", "leadacc")]]))
        return
    from aiogram.types import BufferedInputFile
    from app.tenant.client_bot import _qr_png, _QR_CAPTION
    qr_msg = await cb.message.answer_photo(
        BufferedInputFile(_qr_png(res.qr_url), "tg_qr.png"), caption=_QR_CAPTION)
    old = _MYACC_QR_TASKS.pop(aid, None)
    if old and not old.done():
        old.cancel()
    _MYACC_QR_TASKS[aid] = asyncio.create_task(
        _myacc_qr_wait(cb.message, state, aid, qr_msg, res.gen))


async def _myacc_qr_wait(msg: Message, state: FSMContext, aid: int,
                         qr_msg: Message, gen: int = 0):
    """Фон: ждём скан (как _qr_wait_steps в client_bot.py, но короче — здесь
    нет отдельного шага 2FA-состояния кабинета, только MyAcc.twofa)."""
    from app.engine import telegram_adapter as tg
    from aiogram.types import BufferedInputFile, InputMediaPhoto
    from app.tenant.client_bot import _qr_png, _QR_CAPTION
    try:
        refreshes = 0
        while True:
            res = await tg.wait_qr(aid, gen, 25)
            if res.step == tg.LoginStep.SUPERSEDED:
                try:
                    await qr_msg.delete()
                except Exception:
                    pass
                return
            if res.step == tg.LoginStep.DONE:
                try:
                    await qr_msg.delete()
                except Exception:
                    pass
                async with get_session() as s:
                    await repo.set_account_secret(s, aid, session=res.session)
                    tid = await repo.get_service_tenant_id(s)
                await _finish_my_login(msg, tid, aid, "Telegram")
                return
            if res.step == tg.LoginStep.NEED_2FA:
                try:
                    await qr_msg.delete()
                except Exception:
                    pass
                await state.update_data(account_id=aid, platform="telegram")
                await state.set_state(MyAcc.twofa)
                await msg.answer("✅ QR отсканирован!\n\nНа аккаунте включён "
                                 "<b>облачный пароль (2FA)</b>. Пришлите его сюда.")
                return
            if res.step == tg.LoginStep.NEED_SCAN:
                refreshes += 1
                if refreshes > 12:                     # ~5 минут
                    await tg._drop_login(aid, disconnect=True)
                    try:
                        await qr_msg.delete()
                    except Exception:
                        pass
                    await msg.answer(
                        "⏳ QR-код истёк (никто не отсканировал за 5 минут). "
                        "Нажмите «Войти по QR» ещё раз.",
                        reply_markup=_kb([[("⬅️ Назад", "leadacc")]]))
                    return
                try:
                    await qr_msg.edit_media(InputMediaPhoto(
                        media=BufferedInputFile(_qr_png(res.qr_url), "tg_qr.png"),
                        caption=_QR_CAPTION))
                except Exception:
                    pass
                continue
            try:
                await qr_msg.delete()
            except Exception:
                pass
            await msg.answer(f"Не удалось войти по QR: {_esc(res.error)}.",
                             reply_markup=_kb([[("⬅️ Назад", "leadacc")]]))
            return
    except asyncio.CancelledError:
        try:
            await qr_msg.delete()
        except Exception:
            pass
        raise
    finally:
        if _MYACC_QR_TASKS.get(aid) is asyncio.current_task():
            _MYACC_QR_TASKS.pop(aid, None)


@router.callback_query(F.data.startswith("myaccin:"))
async def cb_my_account_login(cb: CallbackQuery, state: FSMContext):
    """Войти в УЖЕ заведённый номер (сессия потеряна) — без новой привязки."""
    if not _is_admin(cb.from_user.id):
        await cb.answer("Недоступно", show_alert=True)
        return
    try:
        _, aid_s, pf = cb.data.split(":")
        aid = int(aid_s)
    except (ValueError, IndexError):
        await cb.answer("Не понял аккаунт", show_alert=True)
        return
    from app.models import Account
    async with get_session() as s:
        acc = await s.get(Account, aid)
        if acc is None:
            await cb.answer("Аккаунт не найден", show_alert=True)
            return
        phone, owner_tid = acc.phone, acc.tenant_id
    await state.clear()
    await state.update_data(platform=pf, account_id=aid, phone=phone, tenant_id=owner_tid)
    await cb.answer()
    await _my_account_request_code(cb.message, state, owner_tid, aid, phone, pf)


@router.callback_query(F.data.startswith("myaccchk:"))
async def cb_my_account_check(cb: CallbackQuery):
    """WhatsApp: проверить, состоялась ли привязка после скана QR."""
    if not _is_admin(cb.from_user.id):
        await cb.answer("Недоступно", show_alert=True)
        return
    try:
        aid = int(cb.data.split(":")[1])
    except (ValueError, IndexError):
        await cb.answer("Не понял аккаунт", show_alert=True)
        return
    await cb.answer("Проверяю…")
    from app.engine.manager import ENGINE
    async with get_session() as s:
        tid = await repo.get_service_tenant_id(s)
    okk = await ENGINE.wa_finalize(tid, aid, timeout=10)
    if okk:
        await _finish_my_login(cb.message, tid, aid, "WhatsApp")
    else:
        await cb.message.answer(
            "Пока не вижу привязки. Отсканируйте QR и нажмите «Проверить» ещё раз "
            "(картинка живёт около минуты — если истекла, запросите заново).",
            reply_markup=_kb([[("🔄 Новый QR", "myacc:whatsapp")],
                              [("⬅️ Назад", "leadacc")]]))


async def _finish_my_login(target, tenant_id: int, account_id: int, title: str):
    from app.models import AccountStatus
    from app.engine.manager import ENGINE
    async with get_session() as s:
        await repo.set_account_status(s, account_id, AccountStatus.active)
    try:
        await ENGINE.start_tenant(tenant_id)
    except Exception as e:
        log.warning("служебная контора %s не поднялась: %s", tenant_id, e)
    await target.answer(
        f"✅ <b>{title} подключён.</b> Теперь рассылка контактам может идти "
        f"с этого номера.",
        reply_markup=_kb([[("📱 Мои аккаунты", "leadacc")],
                          [("👥 К контактам", "leads_panel")]]))


@router.callback_query(F.data == "reg_menu")
async def cb_reg_menu(cb: CallbackQuery):
    await cb.answer()
    async with get_session() as s:
        tenants = await repo.list_tenants_by_owner(s, cb.from_user.id)
        with_bots = [t for t in tenants if t.client_bot_username]
    rows = [[("➕ Создать ещё бота рассылки", "onboard")],
            [("🤝 Реферальная программа", "referral")]]
    if _is_admin(cb.from_user.id):
        rows.append([("👥 Контакты и рассылка", "leads_panel")])
        rows.append([("🛠 Админ-панель", "admin_panel")])
    lines = ["✅ <b>Ваши боты рассылки:</b>\n"] if with_bots else ["Меню:"]
    for t in with_bots:
        lines.append(f"  • @{t.client_bot_username} — {_esc(t.company_name) or 'без названия'}")
    await cb.message.answer("\n".join(lines), reply_markup=_kb(rows))


async def _may_run_outreach(tenant_id: int, user_id: int) -> bool:
    """Кому позволено запускать холодную рассылку по базе контактов.

    ADMIN_TG_IDS задан (боевой SaaS) — ТОЛЬКО владельцу сервиса. Раньше пускало по
    can_manage_tenant, то есть «владелец этой конторы». А рассылка уходит с номера
    владельца СЕРВИСА (lead_sender): на живой базе 11.08 это +79055535869, при том
    что кнопку вместе с дайджестом на 1484 контакта получал владелец контор 1 и 3
    (tg 1981260522). Посторонний мог запустить рассылку с чужого номера и
    подставить его под блокировку. Просьба владельца 11.08: «админ-панель и
    рассылка — только у меня».

    ADMIN_TG_IDS пуст — одиночный режим: клиент сам себе владелец и рассылает
    собственным лидам со своего номера. Тогда решает принадлежность к конторе, как
    и раньше. Без этой ветки кнопка «Разослать» не работала бы вообще ни у кого:
    _is_admin при пустом списке возвращает False всем.
    """
    if config.ADMIN_TG_IDS:
        return _is_admin(user_id)
    async with get_session() as s:
        return await repo.can_manage_tenant(s, tenant_id, user_id)


# ─────────── суточный дайджест контактов: подтверждение рассылки ───────────
# Холодная рассылка уходит ОТ ЛИЦА владельца с его же номера, поэтому решение
# принимает он, а не планировщик. До 10.08 вечерняя задача рассылала молча.

@router.callback_query(F.data.startswith("leadtoggle:"))
async def cb_leads_toggle(cb: CallbackQuery):
    """Включить/остановить автооффер лидам ПРЯМО из панели контактов.

    Разбор 18.08. Раньше выключенный автооффер сообщал о себе только так:
    кнопка «Разослать» отвечала «Пропущено: outreach отключён (/leads_resume,
    чтобы включить)». Но /leads_resume объявлена ТОЛЬКО в кабинет-ботах
    клиентов (client_bot.py) — в главном боте её нет, и на ввод команды
    прилетало «Не понял команду. Нажмите /start». Владелец оказывался в тупике:
    бот предлагал команду, которой у него не существует. Тумблер теперь там же,
    где и кнопка рассылки.
    """
    if not _is_admin(cb.from_user.id):
        await cb.answer("Недоступно", show_alert=True)
        return
    try:
        _, action, tid_s = cb.data.split(":")
    except (ValueError, IndexError):
        await cb.answer("Не понял действие", show_alert=True)
        return
    turn_on = (action == "on")
    # tid_s == "all" — одна кнопка «Остановить рассылку» на всю панель
    # (требование 18.08: не плодить кнопки по конторам).
    if tid_s == "all":
        from app.models import Tenant
        from sqlalchemy import select as _select
        async with get_session() as s:
            tenants = (await s.execute(_select(Tenant))).scalars().all()
            for t in tenants:
                await repo.set_lead_outreach_enabled(s, t.id, turn_on)
        await cb.answer("▶️ Рассылка снята с паузы" if turn_on else "⏸ Рассылка остановлена")
        log.info("автооффер лидам %s для ВСЕХ контор — из панели контактов",
                 "ВКЛЮЧЁН" if turn_on else "ОСТАНОВЛЕН")
        await _render_leads_panel(cb.message, cb.from_user.id, edit=True)
        return
    try:
        tid = int(tid_s)
    except ValueError:
        await cb.answer("Не понял, по какой конторе", show_alert=True)
        return
    async with get_session() as s:
        await repo.set_lead_outreach_enabled(s, tid, turn_on)
        t = await repo.get_tenant(s, tid)
    name = (t.company_name if t else "") or f"контора {tid}"
    await cb.answer("▶️ Рассылка снята с паузы" if turn_on else "⏸ Рассылка на паузе")
    log.info("автооффер лидам %s для тенанта %s (%s) — из панели контактов",
             "ВКЛЮЧЁН" if turn_on else "ОСТАНОВЛЕН", tid, name)
    # ОБНОВЛЯЕМ СООБЩЕНИЕ НА МЕСТЕ, а не шлём новое (разбор 18.08).
    # Каждая перерисовка новым сообщением оставляла в чате копию панели со
    # СТАРЫМИ кнопками: их callback_data зафиксирован на состояние момента
    # отрисовки. Владелец нажимал «включить» из копии выше по чату — и на
    # деле выключал (в логе 15:40:36 и 15:40:51 два «ОСТАНОВЛЕН» подряд,
    # хотя человек включал). Правка на месте убирает и путаницу, и мусор.
    await _render_leads_panel(cb.message, cb.from_user.id, edit=True)


@router.callback_query(F.data == "leadsend:all")
async def cb_leads_send_all(cb: CallbackQuery):
    """ОДНА кнопка — разослать по ВСЕМ конторам разом (требование 18.08).

    Раньше у каждой конторы была своя кнопка «Разослать», и на четырёх
    конторах панель превращалась в десяток кнопок. Владелец: «просто всем
    одной кнопкой разослать». Идём по всем конторам подряд, паузу снимаем
    сами, в конце — один короткий итог.
    """
    if not _is_admin(cb.from_user.id):
        await cb.answer("Недоступно", show_alert=True)
        return
    await cb.answer("Запускаю рассылку…")
    try:
        await cb.message.edit_reply_markup(reply_markup=None)   # чтобы не нажали дважды
    except Exception:
        pass
    from app.engine.manager import ENGINE
    from app.models import Tenant
    from sqlalchemy import select as _select
    async with get_session() as s:
        tenants = (await s.execute(_select(Tenant))).scalars().all()
        ids = [(t.id, t.company_name or f"контора {t.id}") for t in tenants]

    sent_total = 0
    lines = []
    for tid, name in ids:
        async with get_session() as s:
            leads = await repo.list_max_leads(s, tid, only_uncontacted=True)
            if not leads:
                continue
            # Кнопка «Разослать» — это и есть решение отправлять; отдельного
            # включения не требуем (см. cb_leads_send).
            if not await repo.is_lead_outreach_enabled(s, tid):
                await repo.set_lead_outreach_enabled(s, tid, True)
        try:
            res = await ENGINE.max_run_lead_pipeline(tid)
        except Exception as e:
            log.exception("рассылка лидам тенанта %s упала", tid)
            lines.append(f"• {_esc(name)}: ошибка — {_esc(str(e)[:80])}")
            continue
        n = res.get("offers_sent") or 0
        sent_total += n
        if n:
            lines.append(f"• {_esc(name)}: <b>{n}</b>")
        elif res.get("error"):
            lines.append(f"• {_esc(name)}: {_esc(str(res['error'])[:90])}")
        elif res.get("skipped"):
            lines.append(f"• {_esc(name)}: {_esc(str(res['skipped'])[:90])}")

    head = (f"📨 Отправлено предложений: <b>{sent_total}</b>" if sent_total
            else "📨 Ничего не отправлено")
    body = ("\n" + "\n".join(lines)) if lines else ""
    tail = ("\n\nОстальным напишем в следующие дни — дневной лимит бережёт "
            "номера от блокировки." if sent_total else "")
    await cb.message.answer(head + body + tail)


@router.callback_query(F.data.startswith("leadsend:"))
async def cb_leads_send(cb: CallbackQuery):
    try:
        tid = int(cb.data.split(":")[1])
    except (ValueError, IndexError):
        await cb.answer("Не понял, по какой конторе", show_alert=True)
        return
    if not await _may_run_outreach(tid, cb.from_user.id if cb.from_user else 0):
        await cb.answer("Рассылка доступна только владельцу сервиса.", show_alert=True)
        return
    await cb.answer("Запускаю рассылку…")
    try:
        await cb.message.edit_reply_markup(reply_markup=None)   # чтобы не нажали дважды
    except Exception:
        pass
    # САМА СНИМАЕТ ПАУЗУ (разбор 18.08). Нажатие «Разослать» — это и есть
    # явное решение человека отправлять; требовать перед ним ещё и включить
    # тумблер значит городить второй шаг на ровном месте. Раньше в этом случае
    # приходило «Пропущено: outreach отключён», и владелец не понимал, почему
    # рассылка не идёт, хотя кнопку нажал.
    async with get_session() as s:
        if not await repo.is_lead_outreach_enabled(s, tid):
            await repo.set_lead_outreach_enabled(s, tid, True)
            log.info("автооффер лидам включён автоматически по кнопке «Разослать» "
                     "(тенант %s)", tid)
    from app.engine.manager import ENGINE
    try:
        res = await ENGINE.max_run_lead_pipeline(tid)
    except Exception as e:
        log.exception("рассылка лидам тенанта %s упала", tid)
        await cb.message.answer(f"⚠️ Рассылка не выполнена: {e}")
        return
    if res.get("error"):
        await cb.message.answer(f"⚠️ Не отправлено. Причина: {res['error']}")
    elif res.get("skipped"):
        await cb.message.answer(f"⏭ Пропущено: {res['skipped']}")
    elif res.get("offers_sent"):
        extra = (f" (не доставлено: {res['offers_failed']})"
                 if res.get("offers_failed") else "")
        await cb.message.answer(
            f"📨 Отправлено предложений: <b>{res['offers_sent']}</b>{extra}\n"
            "Остальным напишем в следующие дни — дневной лимит бережёт номер "
            "от блокировки.")
    else:
        await cb.message.answer("Новых адресатов не нашлось — всем уже писали.")


@router.callback_query(F.data.startswith("leadskip:"))
async def cb_leads_skip(cb: CallbackQuery):
    try:
        _tid = int(cb.data.split(":")[1])
    except (ValueError, IndexError):
        _tid = 0
    if not await _may_run_outreach(_tid, cb.from_user.id if cb.from_user else 0):
        await cb.answer("Рассылка доступна только владельцу сервиса.", show_alert=True)
        return
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await cb.answer("Хорошо, сегодня не рассылаем")
    await cb.message.answer("Ок, рассылку не запускал. Контакты остались в базе — "
                            "предложу снова завтра.")


def build_dispatcher() -> tuple[Bot, Dispatcher]:
    if not config.REGISTRAR_BOT_TOKEN:
        raise RuntimeError("REGISTRAR_BOT_TOKEN не задан в .env")
    bot = Bot(config.REGISTRAR_BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    dp.include_router(router)
    return bot, dp
