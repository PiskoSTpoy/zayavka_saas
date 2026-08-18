# -*- coding: utf-8 -*-
"""
Бот-маркетплейс подписок на категории техники (просьба 04.08).

Прототип по образцу конкурента Yellty (@Spec_Tech_Bot): человек (владелец
техники) открывает ЭТОГО бота, тапает интересующие его категории — тап ставит
✅ и подписывает, повторный тап снимает подписку. Когда приходит новая заявка
такой категории, все подписчики получают её ЛИЧНЫМ сообщением — без чатов и
групп, это отдельный канал распространения.

Пока ОТДЕЛЬНЫЙ процесс (marketplace_bot.py) от основного движка рассылки —
явная просьба «сделай отдельно, потом добавим в нашего». Категории и их
ключевые слова переиспользует из ОСНОВНОЙ базы (Category, tenant_id из
config.MARKETPLACE_TENANT_ID) — когда решим интегрировать, push уже можно
будет дёрнуть из app.engine.manager.handle_request по res.matched.
"""
from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app import config, repo
from app.db import get_session
from app.models import Category

log = logging.getLogger("marketplace_bot")
router = Router()


def _e(v) -> str:
    return (str(v or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


async def _safe_edit(msg: Message, text: str, markup: InlineKeyboardMarkup) -> None:
    """Перерисовать существующее сообщение; если Telegram отвечает «не изменилось»
    или редактировать нечего (например, это было /start, а не callback) — просто
    отправить новое, чтобы человек в любом случае увидел актуальный список."""
    try:
        await msg.edit_text(text, reply_markup=markup)
    except Exception as e:
        if "not modified" in str(e).lower():
            return
        try:
            await msg.answer(text, reply_markup=markup)
        except Exception:
            pass


async def _grid(tenant_id: int, tg_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Текст + клавиатура экрана категорий: ✅ перед названием, если уже подписан
    (ровно как у Yellty — «у выбранной категории появится зелёная галочка»)."""
    async with get_session() as s:
        cats = await repo.list_categories(s, tenant_id)
        mine = await repo.mkt_my_subscriptions(s, tg_id)
    cats = sorted(cats, key=lambda c: c.name)
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(cats), 2):
        pair = cats[i:i + 2]
        row = []
        for c in pair:
            label = ("✅ " if c.id in mine else "") + c.name
            row.append(InlineKeyboardButton(text=label, callback_data=f"mkt_cat:{c.id}"))
        rows.append(row)
    n = len(mine)
    text = (
        "🚜 <b>Выбери категории техники, по которым хочешь получать заказы.</b>\n\n"
        "Тап по категории — подписка. Повторный тап — отписка. Заявки этой "
        "категории будут приходить тебе личным сообщением сразу, как появятся.\n\n"
        f"Сейчас подписок: <b>{n}</b>."
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


WELCOME = (
    "👋 Привет! Это бот заказов на спецтехнику.\n\n"
    "Выбери категории техники, которой ты занимаешься — и как только появится "
    "подходящая заявка, я пришлю её тебе сюда, лично. Никаких групповых чатов "
    "и лишнего шума — только твои категории.\n\n"
    "✨ Бесплатно, можно подписаться и отписаться в любой момент — просто "
    "тапай по категориям ниже."
)


@router.message(CommandStart())
async def start(msg: Message):
    tenant_id = config.MARKETPLACE_TENANT_ID
    name = " ".join(x for x in (msg.from_user.first_name, msg.from_user.last_name) if x).strip()
    async with get_session() as s:
        await repo.mkt_ensure_subscriber(s, msg.from_user.id, tenant_id, display_name=name)
    await msg.answer(WELCOME)
    text, kb = await _grid(tenant_id, msg.from_user.id)
    await msg.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("mkt_cat:"))
async def toggle_category(cb: CallbackQuery):
    tenant_id = config.MARKETPLACE_TENANT_ID
    try:
        cat_id = int(cb.data.split(":", 1)[1])
    except ValueError:
        await cb.answer()
        return
    async with get_session() as s:
        row = await s.get(Category, cat_id)
        cat_name = row.name if row else "категория"
        now_subscribed = await repo.mkt_toggle_subscription(s, cb.from_user.id, cat_id)
    await cb.answer(
        f"✅ Теперь вы будете получать заявки по категории «{cat_name}»" if now_subscribed
        else f"❌ Вы отписались от категории «{cat_name}»",
        show_alert=False,
    )
    text, kb = await _grid(tenant_id, cb.from_user.id)
    await _safe_edit(cb.message, text, kb)


@router.message(Command("testpush"))
async def test_push(msg: Message):
    """Админ: /testpush <category_id> <текст заявки> — разослать подписчикам
    категории, чтобы проверить механизм push БЕЗ ждать интеграции с основным
    движком рассылки. Только для ADMIN_TG_IDS (config)."""
    if msg.from_user.id not in config.ADMIN_TG_IDS:
        await msg.answer("Команда только для администратора.")
        return
    parts = (msg.text or "").split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await msg.answer(
            "Использование: <code>/testpush &lt;category_id&gt; &lt;текст заявки&gt;</code>\n"
            "id категорий — числа из «🏷 Группы и категории» основного кабинета.")
        return
    cat_id = int(parts[1])
    text = parts[2]
    async with get_session() as s:
        row = await s.get(Category, cat_id)
        cat_name = row.name if row else f"#{cat_id}"
        subs = await repo.mkt_subscribers_for_category(s, cat_id)
    ok = err = 0
    for tg_id in subs:
        try:
            await msg.bot.send_message(
                tg_id, f"🆕 <b>Новая заявка — {_e(cat_name)}</b>\n\n{_e(text)}")
            ok += 1
        except Exception as e:
            err += 1
            log.warning("testpush: не доставлено tg_id=%s: %s", tg_id, e)
    await msg.answer(f"Разослано подписчикам категории «{cat_name}»: "
                      f"доставлено {ok}, ошибок {err} (всего подписчиков: {len(subs)}).")


async def notify_subscribers(category_id: int, category_name: str, text: str, bot) -> dict:
    """Точка интеграции на будущее: движок рассылки (app.engine.manager) сможет
    дёрнуть эту функцию по каждой matched-категории заявки, чтобы push ушёл
    подписчикам маркетплейса ТЕМ ЖЕ проходом, что и обычная рассылка по группам."""
    async with get_session() as s:
        subs = await repo.mkt_subscribers_for_category(s, category_id)
    ok = err = 0
    for tg_id in subs:
        try:
            await bot.send_message(
                tg_id, f"🆕 <b>Новая заявка — {_e(category_name)}</b>\n\n{_e(text)}")
            ok += 1
        except Exception:
            err += 1
    return {"ok": ok, "error": err, "total": len(subs)}
