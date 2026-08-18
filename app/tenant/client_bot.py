# -*- coding: utf-8 -*-
"""
Клиентский бот-кабинет (свой у каждой конторы). Один код на всех — какой тенант
обслуживается, приходит в хендлеры как workflow-переменная tenant_id (её кладёт
runner при старте бота).

Что умеет кабинет (Фаза 1 — каркас, интеграции логина/рассылки — следующий шаг):
  • знакомство и название конторы;
  • подключить аккаунт (MAX/WhatsApp/Telegram): телефон → код → 2FA;
  • указать чат-источник «Незакрытые заявки {контора}» (+ инструкция по chat_id);
  • группы и категории техники;
  • статус.
"""
from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from app import repo
from app.db import get_session
from app.engine import routing
from app.models import AccountStatus, Platform

log = logging.getLogger("client_bot")
router = Router()

# Надпись на постоянной кнопке возврата в главное меню (см. _home_kb).
# Объявлена здесь, а не рядом с клавиатурой: её использует ФИЛЬТР обработчика, а
# фильтры вычисляются в момент импорта модуля — ниже по файлу имя ещё не существует.
HOME_BUTTON = "🏠 Меню"

PLATFORM_TITLES = {
    Platform.max: "MAX",
    Platform.whatsapp: "WhatsApp",
    Platform.telegram: "Telegram",
}


class Connect(StatesGroup):
    phone = State()
    code = State()
    twofa = State()


class ReqFSM(StatesGroup):
    text = State()   # мастер «📢 Разослать заявку»: ждём текст заявки


class SourceFSM(StatesGroup):
    chat_id = State()
    link = State()   # вход в группу-источник по ссылке-приглашению (как у Арконы)


class CatFSM(StatesGroup):
    name = State()
    keywords = State()
    bulk = State()


def _e(v) -> str:
    """Экранировать пользовательский текст для parse_mode=HTML.

    Название конторы/группы приходит от людей и мессенджеров. Символ «<» (напр.
    «ООО <Спецтех>») превращал сообщение в невалидный HTML — Telegram отвечал
    ошибкой, и экран кабинета просто не открывался.
    """
    return (str(v or "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _norm_err(err) -> str:
    """Текст ошибки в виде, пригодном для сравнения подстрокой.

    Причина существования: сравнивали `"истёк" in res.error`, а адаптер отдавал
    «сессия логина истеклА» — через «е», да ещё в другой форме. Подстрока не
    совпадала, ветка не срабатывала, человек застревал в вводе кода навсегда.
    Приводим к нижнему регистру и схлопываем «ё» в «е», чтобы написание буквы
    больше никогда не решало, работает функция или нет.
    """
    return str(err or "").lower().replace("ё", "е")


def _tg_session_lost(err) -> bool:
    """Контекст входа уничтожен — переотправлять код некуда, только начинать заново."""
    e = _norm_err(err)
    return "сесси" in e and ("истек" in e or "начните заново" in e)


def _tg_code_expired(err) -> bool:
    """Аннулирован сам код, а сессия входа жива — можно выслать новый код."""
    e = _norm_err(err)
    if _tg_session_lost(err):
        return False
    return "истек" in e or "expired" in e or "code_expired" in e


async def _safe_edit(cb, text, markup):
    """Перерисовать экран. Повторный тап по УЖЕ активному пресету даёт тот же текст
    и ту же клавиатуру — Telegram отвечает «message is not modified» (ошибка).
    Ловим её отдельно, чтобы не плодить дубли экрана ответным answer()."""
    try:
        await cb.message.edit_text(text, reply_markup=markup)
    except Exception as e:
        if "not modified" in str(e).lower():
            return
        try:
            await cb.message.answer(text, reply_markup=markup)
        except Exception:
            pass


def _kb(rows):
    def _btn(t, d):
        # Значение-ссылка (http/https/tg) → кнопка-ПЕРЕХОД (url), иначе callback.
        if isinstance(d, str) and d[:8].lower().startswith(("https://", "http://", "tg://")):
            return InlineKeyboardButton(text=t, url=d)
        return InlineKeyboardButton(text=t, callback_data=d)
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn(t, d) for t, d in row] for row in rows
    ])


# Кнопки, которые ПРОДОЛЖАЮТ начатый диалог и потому не должны сбрасывать состояние
# (srcplat: дочитывает отложенный chat_id из state; tgm: — выбор способа входа в
# Telegram, ему нужны account_id/phone из state).
# reconn: — подтверждение переподключения живого номера: обработчику нужны
# account_id/phone из состояния, поэтому сбрасывать его нельзя (та же причина,
# что у tgm: — иначе выбор способа входа терял бы номер).
_KEEP_STATE = ("srcplat:", "noop", "tgm:", "reconn:")


# ─────────────── НАСТРОЙКИ КОНТОРЫ МЕНЯЕТ ТОЛЬКО ВЛАДЕЛЕЦ ────────────────
# Правило одно и в одном месте: 28 обработчиков групп, категорий и настроек
# рассылки не проверяли права вообще, хотя middleware в runner.py признак
# владельца прокидывает, а в полутора десятках других мест файла проверка стоит.
# Любой сотрудник команды мог одной кнопкой убрать всех получателей конторы или
# переставить лимит групп на заявку — то есть выключить рассылку всем коллегам.
#
# Гейт стоит на ИЗМЕНЯЮЩИХ действиях. Просмотр (открыть список получателей,
# полистать страницы, посмотреть категории) остаётся всем: сотруднику важно
# понимать, куда уходят его заявки, и это ничего не ломает.
_OWNER_ONLY_ACTIONS = (
    "cat_seed", "cat_add", "cat_bulk",     # состав категорий техники
    "bindtg:", "freetg:",                  # привязка чатов к категориям
    "revdel:", "revon:", "revaddi:",       # состав получателей
    "groleset:", "grouni:", "grodel:",     # роли чатов
    "pace_",                               # темп, лимиты, ступени активности
)


@router.callback_query.middleware()          # ВНУТРЕННЯЯ, не outer — см. ниже
async def _only_owner_settings(handler, event, data):
    """Не пускать сотрудника к настройкам, влияющим на всю контору.

    ⚠️ Именно inner middleware. Признак владельца ставит middleware кабинета в
    runner.py (`dp.callback_query.middleware`), и в outer-обработчике роутера
    его в `data` ЕЩЁ НЕТ: проверено прогоном через настоящий Dispatcher —
    гейт молча резал и самого владельца, потому что `data.get("is_owner")`
    возвращал None. Внутренние middleware выполняются непосредственно перед
    обработчиком, когда данные уже собраны.
    """
    d = getattr(event, "data", "") or ""
    if d.startswith(_OWNER_ONLY_ACTIONS) and not data.get("is_owner"):
        try:
            await event.answer(
                "Эту настройку меняет только владелец кабинета — она общая для "
                "всей компании. Смотреть можно, менять нет.",
                show_alert=True)
        except Exception:
            pass
        return None
    return await handler(event, data)


@router.callback_query.outer_middleware()
async def _drop_stale_fsm(handler, event, data):
    """Любая НАВИГАЦИОННАЯ кнопка сбрасывает незаконченный диалог.

    Баг: клиент нажал «✍️ Указать ID вручную» (включился ввод источника), передумал
    и ушёл в другое меню — состояние оставалось висеть. Любое следующее число,
    отправленное в чат, молча становилось чатом-источником, и заявки переставали
    ловиться.
    """
    state = data.get("state")
    d = getattr(event, "data", "") or ""
    if state is not None and not d.startswith(_KEEP_STATE):
        try:
            if await state.get_state() is not None:
                await state.clear()
        except Exception:
            pass
    return await handler(event, data)


# Признак владельца ТЕКУЩЕГО запроса. Ставится middleware'ом (runner.py) один раз
# на апдейт и читается меню по умолчанию.
#
# Зачем контекст, а не аргумент: `_main_menu()` зовётся из 40+ мест, и почти везде
# — без аргумента, а дефолт был False. Из-за этого владелец после любого действия
# (отправил заявку, открыл помощь, подключил аккаунт) получал МЕНЮ СОТРУДНИКА:
# пропадали «👥 Команда» и «📈 Статистика», зато появлялась «🚪 Выйти из команды»,
# которая ему всегда отвечает отказом. Меню «прыгало» между двумя видами.
# Явный аргумент по-прежнему приоритетнее — там, где он передаётся осознанно.
_CUR_IS_OWNER: ContextVar[bool] = ContextVar("cur_is_owner", default=False)


def set_request_owner(flag: bool) -> None:
    """Вызывается middleware'ом кабинета перед обработчиком."""
    _CUR_IS_OWNER.set(bool(flag))


def _main_menu(is_owner: bool | None = None) -> InlineKeyboardMarkup:
    if is_owner is None:
        is_owner = _CUR_IS_OWNER.get()
    # ГЛАВНОЕ ДЕЙСТВИЕ — сверху и крупно: заявка отправляется ПРЯМО ЗДЕСЬ, в боте.
    # Никаких групп-источников: написал сюда — улетело по твоим чатам.
    rows = [
        [("📢 Разослать заявку", "newreq")],
        [("📱 Подключить аккаунт", "connect")],
        [("🏷 Группы и категории", "groups")],
        [("⚙️ Настройки рассылки", "pacing")],
        [("📊 Статус", "status"), ("❓ Помощь", "help")],
    ]
    # Команду и общую статистику видит только владелец (админ организации):
    # сводка по всем менеджерам — управленческая информация.
    if is_owner:
        rows.append([("👥 Команда", "team"), ("📈 Статистика", "stats")])
    else:
        # Просьба 04.08: сотрудник, зашедший по ссылке, должен уметь САМ выйти из
        # команды (не только владелец может его убрать кнопкой «➖ Убрать»).
        rows.append([("🚪 Выйти из команды", "team_leave")])
    return _kb(rows)


@router.message(CommandStart())
async def start(msg: Message, state: FSMContext, tenant_id: int,
                is_owner: bool = True):
    await state.clear()
    # Клавиатуру ставим ДО приветствия: иначе служебная строчка про кнопку падает
    # ниже меню и человек упирается взглядом в неё, а не в кнопки, ради которых
    # он и нажал /start. Главное сообщение должно остаться последним.
    await _ensure_home_button(msg)
    args = (msg.text or "").split(maxsplit=1)
    invite_arg = args[1] if len(args) > 1 else ""

    async with get_session() as s:
        t = await repo.get_tenant(s, tenant_id)
        company = t.company_name if t else ""
        # На случай, когда владелец заходит впервые после апдейта на «команду»,
        # запишем его строкой в TenantMember с ролью owner — иначе он выпадет из
        # списка команды и по факту прав не потеряет, но экран будет пустой.
        if t and t.owner_tg_id == msg.from_user.id:
            name = " ".join(x for x in (msg.from_user.first_name,
                                        msg.from_user.last_name) if x).strip()
            await repo.ensure_owner_member(s, tenant_id, t.owner_tg_id,
                                            display_name=name)

        # deep-link приглашения: /start team_TOKEN
        if invite_arg.startswith("team_"):
            token = invite_arg[len("team_"):]
            invite_tenant = await repo.consume_team_invite(s, token, msg.from_user.id)
            if invite_tenant is None:
                await msg.answer(
                    "🔒 Приглашение недействительно (отозвано владельцем или ссылка "
                    "битая). Попросите у владельца актуальную ссылку.")
                return
            if invite_tenant != tenant_id:
                await msg.answer(
                    "🔒 Это приглашение — в другой кабинет. Откройте бот из ссылки, "
                    "которую вам прислали.")
                return
            name = " ".join(x for x in (msg.from_user.first_name,
                                        msg.from_user.last_name) if x).strip()
            try:
                await repo.add_member(s, tenant_id, msg.from_user.id, display_name=name)
            except repo.TeamFull:
                # Ссылку могли переслать лишним людям — объясняем, а не роняем бота.
                from app import config as _cfg
                await msg.answer(
                    f"🚫 В команде компании <b>{_e(company) or '—'}</b> уже максимум "
                    f"участников — {_cfg.TEAM_LIMIT} человек по тарифу.\n\n"
                    "Попросите владельца освободить место (убрать неактивного "
                    "сотрудника) — и откройте ссылку снова.")
                return
            await msg.answer(
                f"✅ Готово! Вы добавлены в команду компании "
                f"<b>{_e(company) or '—'}</b>.\n\n"
                "Теперь можно подключить свой мессенджер и рассылать заявки:\n"
                "1) «📱 Подключить аккаунт» — WhatsApp / MAX / Telegram\n"
                "2) «📢 Разослать заявку» — или просто напишите сюда "
                "<code>#заявка ...</code>\n\n"
                "Заявки уходят с ВАШЕГО аккаунта по ВАШИМ чатам.",
                reply_markup=_main_menu(is_owner=False))
            return

    if not is_owner:
        # сотрудник, зашедший без инвайта (обычный /start после первого раза)
        await msg.answer(
            f"👋 Кабинет компании <b>{_e(company) or '—'}</b>.\n\n"
            "<b>Как разослать заявку:</b> напишите её прямо сюда —\n"
            f"<code>{_e(_REQ_EXAMPLE)}</code>\n"
            "или нажмите «📢 Разослать заявку».\n\n"
            "Заявка уйдёт с <b>вашего</b> аккаунта по <b>вашим</b> чатам. "
            "Если ещё не подключили мессенджер — начните с «📱 Подключить аккаунт».",
            reply_markup=_main_menu(is_owner=False))
        return

    await msg.answer(
        f"👋 Кабинет компании <b>{_e(company) or '—'}</b>.\n\n"
        "Пишете заявку сюда — бот сам рассылает её по чатам спецтехники "
        "(WhatsApp, MAX, Telegram) с ВАШЕГО аккаунта. Никаких лишних групп.\n\n"
        "<b>Всего 3 шага:</b>\n"
        "1️⃣ <b>📱 Подключить аккаунт</b> — свой WhatsApp / MAX / Telegram "
        "(тот, что состоит в чатах спецтехники).\n"
        "2️⃣ 🤖 <b>Группы подтянутся сами</b> — бот выгрузит чаты, отсеет личные и "
        "разложит рабочие по категориям (КМУ, экскаватор, самосвал…).\n"
        "3️⃣ <b>📢 Разослать заявку</b> — или просто напишите сюда:\n"
        f"<code>{_e(_REQ_EXAMPLE)}</code>\n\n"
        "<b>Теги:</b> <code>#заявка</code> (нужна техника) · <code>#свободно</code> "
        "(своя простаивает) · <code>#машинист</code> (нужен человек) · "
        "<code>#чс</code> (жалоба — уходит только в чаты чёрного списка).\n"
        "Заявка летит в чаты по типу техники <b>и всегда</b> в общие «спецтехника».\n\n"
        "Добавьте <code>#общий</code> к любому из тегов — заявка уйдёт не только по "
        "вашим чатам, а по чатам ВСЕХ сотрудников команды сразу (подробнее — «❓ "
        "Помощь»).\n\n"
        "Каждый сотрудник подключает свой номер и рассылает по своим чатам — "
        "чужие чаты не задеваются. Повторную заявку (&lt;5 мин) бот не дублирует.\n\n"
        "▶️ Начните с «📱 Подключить аккаунт». Сотрудников — через «👥 Команда».",
        reply_markup=_main_menu(is_owner=True),
    )


async def _ensure_home_button(msg: Message) -> None:
    """Поставить постоянную кнопку «🏠 Меню» под полем ввода.

    Отдельным сообщением, потому что Telegram не даёт прикрепить к одному
    сообщению и inline-меню, и клавиатуру под полем ввода — а меню важнее.
    Сообщение короткое и одноразовое по смыслу: клавиатура остаётся висеть.
    """
    try:
        await msg.answer("👇 Кнопка <b>«🏠 Меню»</b> внизу вернёт сюда из любого места.",
                         reply_markup=_home_kb())
    except Exception:
        pass   # не смогли поставить клавиатуру — это не повод ронять /start


@router.message(F.text == HOME_BUTTON)
async def home_button(msg: Message, state: FSMContext, tenant_id: int,
                      is_owner: bool = True):
    """Возврат в главное меню по кнопке.

    Стоит ВЫШЕ мастеров и приёмника заявок намеренно: кнопка обязана работать и
    посреди недоделанного диалога (ввод кода, мастер заявки), иначе человек в нём
    застревает — ради этого и просили кнопку. Состояние при этом сбрасываем, чтобы
    следующий текст не улетел в брошенный диалог.

    Без этого обработчика нажатие ушло бы в приёмник свободного текста ниже, и бот
    отвечал бы на «🏠 Меню» подсказкой «как отправить заявку».
    """
    await state.clear()
    await msg.answer("🏠 <b>Главное меню</b>", reply_markup=_main_menu(is_owner=is_owner))


@router.callback_query(F.data == "menu")
async def to_menu(cb: CallbackQuery, state: FSMContext, is_owner: bool = True):
    await state.clear()
    await cb.message.answer("Меню:", reply_markup=_main_menu(is_owner=is_owner))
    await cb.answer()


_HELP_TEXT = (
    "❓ <b>Помощь — частые вопросы</b>\n\n"
    "<b>Код из мессенджера не приходит / не подходит.</b>\n"
    "Введите его сразу (код живёт 1–2 минуты). Для Telegram — с пробелами между "
    "цифр (<code>1 2 3 4 5</code>), иначе он аннулируется. Не пришёл — начните "
    "подключение заново, придёт новый.\n\n"
    "<b>MAX пишет «Must be NEW session» или не проходит облачный пароль (2FA).</b>\n"
    "Это сбой сессии MAX. Начните заново: «📱 Подключить аккаунт» → MAX → номер → "
    "новый код → пароль. После 3 неудач вход сбрасывается сам.\n\n"
    "<b>Telegram «остановил вход» по коду.</b>\n"
    "Используйте вход <b>по QR-коду</b> — он надёжнее: «Подключить аккаунт» → "
    "Telegram → «📷 По QR-коду».\n\n"
    "<b>WhatsApp пишет «переподключается» / пропадает из сети.</b>\n"
    "Это нормальная работа WhatsApp, а <b>не поломка</b>. Связанное устройство "
    "периодически теряет связь и поднимается само — бот переподключает его "
    "автоматически, ваше участие не нужно. Первые сутки после привязки такие "
    "переподключения обычно самые частые: WhatsApp докачивает историю чатов и "
    "«притирает» новое устройство. <b>Дайте ему день</b> — дальше связь становится "
    "ровной. Пока номер переподключается, заявки по нему просто ждут; всё "
    "остальное (MAX, Telegram) работает как обычно.\n"
    "Привязывать заново <b>не нужно</b>: бот попросит об этом отдельным сообщением "
    "и прямым текстом, только если сессия действительно умерла.\n\n"
    "<b>Телефон завален уведомлениями от WhatsApp.</b>\n"
    "Сообщения «связано новое устройство» приходят на <b>каждую</b> привязку — это "
    "системное уведомление самого WhatsApp, отключить его нельзя. Поэтому не "
    "привязывайте номер повторно «на всякий случай»: каждая лишняя привязка = ещё "
    "одно такое уведомление. Ждите, пока бот переподключится сам.\n\n"
    "<b>WhatsApp просит «связать устройство» снова и снова.</b>\n"
    "Значит номер не завершил привязку. Код запрашивается только когда вы жмёте "
    "«Подключить», сам он больше не спамит. Привяжите заново из кабинета.\n\n"
    "<b>Какие теги понимает бот?</b>\n"
    "• <code>#заявка</code> — нужна техника. Уходит в ваши чаты по типу техники "
    "(кран → крановые чаты) <b>и всегда</b> в общие чаты «спецтехника».\n"
    "• <code>#свободно</code> — своя техника простаивает, предлагаете её.\n"
    "• <code>#машинист</code> — нужен человек (машинист, оператор, водитель).\n"
    "• <code>#чс</code> — жалоба или пробивка контрагента. Уходит <b>только</b> в "
    "чаты чёрного списка и никогда в обычные чаты техники.\n"
    "Тег можно не писать, если отправляете через «📢 Разослать заявку».\n\n"
    "<b>#общий — разослать по чатам ВСЕЙ команды, не только своим.</b>\n"
    "Добавьте <code>#общий</code> к любому из тегов выше (например "
    "<code>#общий #заявка ...</code>) — заявка уйдёт по чатам КАЖДОГО сотрудника, "
    "у кого подключён мессенджер, а не только по вашим. Владельцу тег доступен "
    "всегда. Сотруднику — только если владелец разрешил это ИМЕННО ЕМУ в «👥 "
    "Команда» (по умолчанию выключено у каждого). Без разрешения тег у сотрудника "
    "молча не срабатывает — заявка уходит как обычная, по его же чатам, но в "
    "предпросмотре перед отправкой это будет явно написано.\n\n"
    "<b>Заявки не рассылаются.</b>\n"
    "Проверьте: ваш аккаунт подключён и в сети («📊 Статус»), есть группы-получатели "
    "(«🏷 Группы и категории» → «🔍 Проверить и поправить получателей» — чаты бот "
    "подбирает сам). Заявка уходит только по "
    "ВАШИМ чатам — чужие не задействуются (если не указан тег #общий). Повторную "
    "заявку (&lt;5 мин) бот не дублирует специально.\n\n"
    "<b>Как пригласить сотрудника в команду?</b>\n"
    "Владелец: «👥 Команда» → «➕ Пригласить сотрудника» — бот выдаст постоянную "
    "ссылку. Перешлите её любому числу людей (в пределах мест по тарифу), каждый "
    "откроет и сразу получит доступ к кабинету. Ссылка не одноразовая: сотрудник, "
    "вышедший из команды кнопкой «🚪 Выйти из команды», может вернуться той же "
    "ссылкой ещё раз.\n\n"
    "<b>Можно передать управление кабинетом другому?</b>\n"
    "Да: владелец в «👥 Команда» жмёт «👑 Сделать владельцем» рядом с нужным "
    "сотрудником (тот должен уже быть в команде) и подтверждает. Права переходят "
    "сразу; прежний владелец остаётся в команде обычным сотрудником, со своими "
    "подключёнными аккаунтами.\n\n"
    "<b>Не помогло?</b> Напишите владельцу сервиса — он подскажет."
)


@router.callback_query(F.data == "help")
async def cb_help(cb: CallbackQuery, is_owner: bool = True):
    await cb.message.answer(_HELP_TEXT, reply_markup=_main_menu(is_owner=is_owner))
    await cb.answer()


@router.message(Command("help"))
async def cmd_help(msg: Message):
    await msg.answer(_HELP_TEXT, reply_markup=_main_menu())


# ─────────────────── лидогенерация: только владелец СЕРВИСА ───────────────────
# Сбор контактов из рабочих чатов и холодная рассылка по ним — инструмент
# продвижения самого сервиса, а не функция кабинета клиента. Рассылка уходит с
# номера владельца сервиса (lead_sender), поэтому запускать её вправе только он.
#
# Инцидент 11.08: команды были закрыты лишь `is_owner` («владелец этого
# кабинета»), то есть доступны каждому клиенту. Владелец контор 1 и 3 (tg
# 1981260522) мог выгрузить 1484 контакта и командой /leads_send_now запустить
# рассылку с номера +79055535869, подставив чужой номер под блокировку.
#
# ADMIN_TG_IDS пуст — сервис работает как одиночный кабинет (клиент сам себе
# владелец, рассылает собственным лидам). Тогда решает прежний `is_owner`.
def _is_service_owner(user_id: int, is_owner: bool = False) -> bool:
    from app import config as _cfg
    if not _cfg.ADMIN_TG_IDS:
        return bool(is_owner)
    return int(user_id or 0) in _cfg.ADMIN_TG_IDS


_LEADS_DENIED = ("Раздел «контакты и рассылка» ведёт владелец сервиса — "
                 "в вашем кабинете он не нужен.")


async def _deny_leads(target, alert: bool = False) -> None:
    """Единый отказ для lead-команд/кнопок кабинета."""
    if alert:
        await target.answer(_LEADS_DENIED, show_alert=True)
    else:
        await target.answer(_LEADS_DENIED)


@router.message(Command("import_leads"))
async def cmd_import_leads(msg: Message, tenant_id: int, is_owner: bool = True):
    """Просьба 06.08: пройти по MAX-чатам спецтехники и запомнить, кто в них
    сам пишет — потенциальный клиент нашего сервиса рассылки. Сам импорт
    ничего не отправляет — но раз в сутки (см. max_run_lead_pipeline в
    heartbeat) несвязанным лидам САМ уходит небольшой пакет оффера, если
    outreach не выключен командой /leads_pause."""
    if not _is_service_owner(msg.from_user.id, is_owner):
        await _deny_leads(msg)
        return
    wait = await msg.answer("⏳ Читаю историю MAX-чатов спецтехники…")
    from app.engine.manager import ENGINE
    res = await ENGINE.max_import_leads(tenant_id)
    try:
        await wait.delete()
    except Exception:
        pass
    if res.get("error"):
        await msg.answer(f"❌ {_e(res['error'])}")
        return
    lines = [
        "📇 <b>Импорт лидов из MAX завершён.</b>",
        f"Чатов просмотрено: {res['chats_scanned']} из {res['chats_total']}.",
        f"Новых контактов: <b>{res['new_leads']}</b>",
        f"Уже были в списке: {res['already_known']}",
    ]
    if res.get("errors"):
        lines.append(f"\n⚠️ Не удалось прочитать {len(res['errors'])} чат(ов) — "
                     "возможно, потеряны права или чат недоступен.")
    async with get_session() as s:
        leads = await repo.list_max_leads(s, tenant_id, only_uncontacted=True)
        outreach_on = await repo.is_lead_outreach_enabled(s, tenant_id)
        cap = await repo.get_lead_daily_cap(s, tenant_id)
    if leads:
        lines.append(f"\n<b>Несвязанные контакты ({len(leads)}):</b>")
        for l in leads[:20]:
            name = l.display_name or f"id{l.external_id}"
            lines.append(f"  • {_e(name)} — «{_e(l.source_chat_title)}», "
                         f"{l.msg_count} сообщ.: <i>{_e(l.sample_text[:80])}</i>")
        if len(leads) > 20:
            lines.append(f"  … и ещё {len(leads) - 20}.")
    async with get_session() as s:
        dm_lo, dm_hi = await repo.get_lead_dm_pause(s, tenant_id)
    lines.append(
        f"\n{'🟢 Автооффер ВКЛЮЧЁН' if outreach_on else '🔴 Автооффер ВЫКЛЮЧЕН'} — "
        f"раз в сутки уходит не больше {cap} сообщ. несвязанным лидам, с паузами "
        f"{dm_lo}-{dm_hi}с между сообщениями (холодная личка — риск для аккаунта, поэтому "
        "порциями).\n"
        "<code>/leads_pause</code> — остановить, <code>/leads_resume</code> — включить, "
        "<code>/leads_cap N</code> — дневной лимит, <code>/leads_pause_dm МИН МАКС</code> — "
        "пауза между сообщениями, <code>/lead_offer текст</code> — "
        "поменять текст оффера (<code>{bot}</code> заменится на ссылку на бота).")
    await msg.answer("\n".join(lines))


@router.message(Command("leads_pause"))
async def cmd_leads_pause(msg: Message, tenant_id: int, is_owner: bool = True):
    if not _is_service_owner(msg.from_user.id, is_owner):
        await _deny_leads(msg)
        return
    async with get_session() as s:
        await repo.set_lead_outreach_enabled(s, tenant_id, False)
    await msg.answer("🔴 Автооффер лидам остановлен. Уже собранный список никуда не делся "
                     "— включить обратно: <code>/leads_resume</code>.")


@router.message(Command("leads_resume"))
async def cmd_leads_resume(msg: Message, tenant_id: int, is_owner: bool = True):
    if not _is_service_owner(msg.from_user.id, is_owner):
        await _deny_leads(msg)
        return
    async with get_session() as s:
        await repo.set_lead_outreach_enabled(s, tenant_id, True)
    await msg.answer("🟢 Автооффер лидам снова включён (не чаще раза в сутки, малыми порциями).")


@router.message(Command("leads_cap"))
async def cmd_leads_cap(msg: Message, tenant_id: int, is_owner: bool = True):
    if not _is_service_owner(msg.from_user.id, is_owner):
        await _deny_leads(msg)
        return
    parts = (msg.text or "").split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""
    if not arg.isdigit() or int(arg) <= 0:
        async with get_session() as s:
            cur = await repo.get_lead_daily_cap(s, tenant_id)
        await msg.answer(f"Сейчас: <b>{cur}</b> сообщ./сутки.\n"
                         "Использование: <code>/leads_cap N</code> — целое число больше 0.")
        return
    async with get_session() as s:
        await repo.set_lead_daily_cap(s, tenant_id, int(arg))
    await msg.answer(f"✅ Дневной лимит автооффера: {arg} сообщ./сутки.")


@router.message(Command("leads_pause_dm"))
async def cmd_leads_pause_dm(msg: Message, tenant_id: int, is_owner: bool = True):
    """Пауза МЕЖДУ отправками (не путать с /leads_pause — тот вкл/выкл целиком).
    Per-tenant, а не глобальная константа — просьба 17.08 ускорить темп для
    ОДНОГО кабинета не должна незаметно разогнать чужую (Аркона) рассылку."""
    if not _is_service_owner(msg.from_user.id, is_owner):
        await _deny_leads(msg)
        return
    parts = (msg.text or "").split()
    if len(parts) != 3 or not (parts[1].isdigit() and parts[2].isdigit()):
        async with get_session() as s:
            lo, hi = await repo.get_lead_dm_pause(s, tenant_id)
        await msg.answer(f"Сейчас: пауза <b>{lo}-{hi} сек</b> между сообщениями лидам.\n"
                         "Использование: <code>/leads_pause_dm МИН МАКС</code> — "
                         "например <code>/leads_pause_dm 15 30</code>.")
        return
    lo, hi = int(parts[1]), int(parts[2])
    async with get_session() as s:
        await repo.set_lead_dm_pause(s, tenant_id, lo, hi)
    await msg.answer(f"✅ Пауза между сообщениями лидам: {min(lo,hi)}-{max(lo,hi)} сек.")


@router.message(Command("leads_account"))
async def cmd_leads_account(msg: Message, tenant_id: int, is_owner: bool = True):
    """С какого MAX-номера этого кабинета уходит автооффер лидам.

    Разбор 06.08: у кабинета может быть подключено НЕСКОЛЬКО MAX-аккаунтов
    (мультименеджерский кабинет) — раньше пайплайн молча брал первый попавшийся
    живой, и рассылка один раз ушла с номера менеджера, а не владельца. Теперь
    при нескольких номерах выбор ОБЯЗАТЕЛЕН и делается явно здесь."""
    if not _is_service_owner(msg.from_user.id, is_owner):
        await _deny_leads(msg)
        return
    async with get_session() as s:
        accs = await repo.list_accounts(s, tenant_id, Platform.max)
        chosen = await repo.get_lead_outreach_account_id(s, tenant_id)
    if not accs:
        await msg.answer("У этого кабинета нет ни одного подключённого MAX-номера.")
        return
    if len(accs) == 1:
        await msg.answer(f"У этого кабинета подключён один MAX-номер — "
                         f"<b>{_e(accs[0].phone)}</b>, автооффер лидам идёт с него, "
                         "выбирать не из чего.")
        return
    rows = []
    for a in accs:
        mark = " ✅" if a.id == chosen else ""
        rows.append([InlineKeyboardButton(text=f"{a.phone}{mark}",
                                          callback_data=f"leadsacc:{tenant_id}:{a.id}")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    await msg.answer("У этого кабинета несколько MAX-номеров. Выберите, с какого "
                     "должен идти автооффер лидам:", reply_markup=kb)


@router.callback_query(F.data.startswith("leadsacc:"))
async def cb_leads_account_pick(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    if not is_owner:
        await cb.answer("Команда только для владельца кабинета.", show_alert=True)
        return
    try:
        _, target_tid, account_id = cb.data.split(":")
        target_tid, account_id = int(target_tid), int(account_id)
    except (ValueError, IndexError):
        await cb.answer(); return
    if target_tid != tenant_id:
        await cb.answer("Кнопка была показана для другого кабинета — откройте "
                        "«/leads_account» здесь заново.", show_alert=True)
        return
    from app.models import Account
    async with get_session() as s:
        acc = await s.get(Account, account_id)
        if acc is None or acc.tenant_id != tenant_id or acc.platform != Platform.max:
            await cb.answer("Этот номер уже отключён или принадлежит другому кабинету.",
                           show_alert=True)
            return
        await repo.set_lead_outreach_account_id(s, tenant_id, account_id)
        phone = acc.phone
    await cb.answer("Сохранено")
    await cb.message.answer(f"✅ Автооффер лидам теперь идёт с <b>{_e(phone)}</b>.")


@router.message(Command("lead_offer"))
async def cmd_lead_offer(msg: Message, tenant_id: int, is_owner: bool = True):
    if not _is_service_owner(msg.from_user.id, is_owner):
        await _deny_leads(msg)
        return
    parts = (msg.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        async with get_session() as s:
            cur = await repo.get_lead_offer_text(s)
        preview = (cur.replace("{bot}", "@ваш_бот")
                     .replace("{personal}", repo.lead_personal_line(3, "Краны Москва")))
        await msg.answer(
            "Текущий текст оффера (превью с примером персонализации):\n\n" + preview +
            "\n\nИзменить: <code>/lead_offer текст</code>\n"
            "<code>{bot}</code> заменится на ссылку на бота, "
            "<code>{personal}</code> — на строку персонализации по данным лида "
            "(«вижу, что вы часто пишете…» активному автору, мягче — разовому).")
        return
    async with get_session() as s:
        await repo.set_lead_offer_text(s, parts[1])
    await msg.answer("✅ Текст оффера обновлён.")


@router.message(Command("leads_send_now"))
async def cmd_leads_send_now(msg: Message, tenant_id: int, is_owner: bool = True):
    """Просьба 06.08: не ждать автозапуска в 22:00 — тот же самый пайплайн
    (лимит/сутки, пауза 30-90с между сообщениями, защита от дублей) можно
    запустить вручную прямо сейчас. Ограничение по времени суток жило ТОЛЬКО
    в автопланировщике (heartbeat), не в самом max_run_lead_pipeline."""
    if not _is_service_owner(msg.from_user.id, is_owner):
        await _deny_leads(msg)
        return
    async with get_session() as s:
        cap = await repo.get_lead_daily_cap(s, tenant_id)
    wait = await msg.answer(f"⏳ Отправляю оффер несвязанным лидам (до {cap} шт., "
                            "с паузами 30-90с между сообщениями — это может занять "
                            "время, не закрывайте бота)…")
    from app.engine.manager import ENGINE
    res = await ENGINE.max_run_lead_pipeline(tenant_id)
    try:
        await wait.delete()
    except Exception:
        pass
    if res.get("error"):
        await msg.answer(f"❌ {_e(res['error'])}")
        return
    if res.get("skipped"):
        await msg.answer(f"⏭ Пропущено: {_e(res['skipped'])}.")
        return
    if not res.get("batch_size"):
        imp = res.get("import") or {}
        extra = (f" Заодно нашлось {imp['new_leads']} новых контактов при повторном импорте "
                f"— в следующий раз уйдут им." if imp.get("new_leads") else "")
        await msg.answer("✅ Свежих несвязанных лидов сейчас нет — все, кого нашли, уже "
                         f"получили сообщение.{extra}")
        return
    lines = [
        "✅ <b>Рассылка лидам завершена.</b>",
        f"Отправлено: <b>{res['offers_sent']}</b> из {res['batch_size']} в пачке "
        f"(дневной лимит {res['daily_cap']}).",
    ]
    if res.get("offers_failed"):
        lines.append(f"Не удалось отправить: {res['offers_failed']} "
                     "(номер мог заблокировать чужие сообщения — это нормально, "
                     "не мешает остальным).")
    imp = res.get("import") or {}
    if imp.get("new_leads"):
        lines.append(f"Заодно нашлось {imp['new_leads']} новых контактов при повторном импорте.")
    lines.append("\nСледующий автозапуск — сегодня в 22:00 (если не отправляли ещё раз "
                 "руками до этого) или снова командой <code>/leads_send_now</code>.")
    await msg.answer("\n".join(lines))


# ----------------------------- подключить аккаунт ----------------------------
@router.callback_query(F.data == "connect")
async def connect_choose(cb: CallbackQuery):
    from app import config as _cfg
    rows = [[("MAX", "conn:max")], [("Telegram", "conn:telegram")]]
    # WhatsApp показываем только если он включён (линк-устройство Baileys нестабильно
    # → пуш-спам, поэтому по умолчанию скрыт; работаем на MAX/Telegram).
    if _cfg.WHATSAPP_ENABLED:
        rows.insert(1, [("WhatsApp", "conn:whatsapp")])
    rows.append([("⬅️ Назад", "menu")])
    await cb.message.answer(
        "Какой аккаунт подключаем? Это <b>живой номер</b>, с которого пойдёт рассылка.",
        reply_markup=_kb(rows),
    )
    await cb.answer()


def _home_kb() -> ReplyKeyboardMarkup:
    """Постоянная кнопка «🏠 Меню» под полем ввода.

    Просьба 12.08: чтобы вернуться в начало, приходилось вручную набирать /start —
    команду ещё надо вспомнить и найти в списке. Кнопка висит внизу экрана всегда
    и возвращает в главное меню из любого места, включая недоделанный диалог
    (ввод кода, мастер заявки): обработчик стоит ВЫШЕ них и сбрасывает состояние.

    is_persistent=True — иначе Telegram прячет клавиатуру, и кнопка «пропадает»
    ровно тогда, когда человек её ищет.
    """
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=HOME_BUTTON)]],
        resize_keyboard=True, is_persistent=True,
        input_field_placeholder="Напишите заявку или нажмите «🏠 Меню»")


def _share_phone_kb() -> ReplyKeyboardMarkup:
    """Нативная кнопка Telegram «поделиться своим номером» (request_contact).
    По ней клиент отдаёт СВОЙ номер одним тапом, без ручного ввода."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📱 Поделиться моим номером", request_contact=True)]],
        resize_keyboard=True, one_time_keyboard=True,
        input_field_placeholder="или впишите номер: +79990001122")


@router.callback_query(F.data.startswith("conn:"))
async def connect_platform(cb: CallbackQuery, state: FSMContext):
    platform = Platform(cb.data.split(":", 1)[1])
    await state.set_state(Connect.phone)
    await state.update_data(platform=platform.value)
    if platform == Platform.whatsapp:
        head = ("WhatsApp подключается по коду привязки. Укажите номер аккаунта — "
                "нажмите кнопку ниже (если это ВАШ номер) или впишите вручную в формате "
                "<code>+79990001122</code>. Дальше пришлём код привязки.")
    else:
        head = (f"Подключаем {PLATFORM_TITLES[platform]}. Укажите номер — нажмите кнопку "
                "ниже (если это ВАШ номер) или впишите вручную <code>+79990001122</code>. "
                "На него придёт код подтверждения.")
    # Кнопка «поделиться» отдаёт ТОЛЬКО собственный номер клиента (ограничение
    # Telegram). Для чужих/выделенных номеров остаётся ручной ввод.
    await cb.message.answer(head, reply_markup=_share_phone_kb())
    await cb.answer()


@router.message(Connect.phone, F.contact)
async def connect_got_contact(msg: Message, state: FSMContext, tenant_id: int):
    """Клиент нажал «Поделиться моим номером» — берём номер из контакта.
    Telegram отдаёт по этой кнопке только СОБСТВЕННЫЙ номер пользователя."""
    c = msg.contact
    # Чужой контакт (переслал карточку другого человека) — не наш кейс.
    if c.user_id and msg.from_user and c.user_id != msg.from_user.id:
        await msg.answer("Это номер другого человека. Поделитесь СВОИМ номером кнопкой "
                         "или впишите номер вручную.", reply_markup=_share_phone_kb())
        return
    phone = (c.phone_number or "").strip()
    if not phone.startswith("+"):
        phone = "+" + phone.lstrip("+")
    await _do_connect_phone(msg, state, tenant_id, phone)


@router.message(Connect.phone, F.text)
async def connect_got_phone(msg: Message, state: FSMContext, tenant_id: int):
    phone = msg.text.strip().replace(" ", "")
    if not phone.startswith("+") or not phone[1:].isdigit() or len(phone) < 11:
        await msg.answer("Формат номера неверный. Пример: <code>+79990001122</code>")
        return
    await _do_connect_phone(msg, state, tenant_id, phone)


async def _do_connect_phone(msg: Message, state: FSMContext, tenant_id: int, phone: str,
                            manager_id: int | None = None):
    """Общий путь подключения по полученному номеру (из ручного ввода или из
    кнопки «поделиться номером»). Убираем reply-клавиатуру, дальше как раньше.

    manager_id: явно передать, когда `msg` — это НЕ настоящее входящее сообщение
    человека (напр. `cb.message` из callback — там `from_user` окажется САМИМ
    БОТОМ, не нажавшим кнопку человеком!). Баг 06.08: перенос номера между
    конторами звал этот путь с `cb.message`, и WhatsApp-аккаунт записывался на
    manager_tg_id = id бота — владелец потом видел «у вас не подключён ни один
    мессенджер», хотя аккаунт реально был подключён (просто не на его id)."""
    if not phone.startswith("+") or not phone[1:].isdigit() or len(phone) < 11:
        await msg.answer("Не удалось разобрать номер. Впишите в формате "
                         "<code>+79990001122</code>.", reply_markup=_share_phone_kb())
        return
    # Убираем клавиатуру «поделиться номером», чтобы не мешала вводить код, и сразу
    # возвращаем постоянную «🏠 Меню»: полное удаление клавиатуры лишало человека
    # кнопки возврата ровно в том месте, где из подключения проще всего застрять.
    try:
        await msg.answer("Принял номер, подключаю…", reply_markup=_home_kb())
    except Exception:
        pass
    data = await state.get_data()
    platform = Platform(data["platform"])
    # Кто подключает — тот и «менеджер» этого аккаунта: заявки с него пойдут по
    # ЕГО группам, а статистика ляжет на него.
    if manager_id is None:
        manager_id = msg.from_user.id if msg.from_user else None
    async with get_session() as s:
        try:
            acc = await repo.add_account(s, tenant_id, platform, phone, manager_tg_id=manager_id)
        except repo.PhoneBusy:
            # Один номер в двух конторах = две привязки устройства, которые выбивают
            # друг друга. Раньше это молча ломало рассылку обеим — теперь объясняем.
            await state.clear()
            async with get_session() as s2:
                busy_acc = await repo.phone_owner_account(s2, platform, phone,
                                                           exclude_tenant_id=tenant_id)
                # Кнопка самообслуживаемого переноса — ТОЛЬКО если человек владеет
                # или состоит в команде ОБЕИХ контор (просьба 06.08). Иначе это была
                # бы дыра: чужой номер можно было бы отключить у другого владельца.
                can_detach = (busy_acc is not None and await repo.can_manage_tenant(
                    s2, busy_acc.tenant_id, msg.from_user.id))
            rows = []
            if can_detach:
                rows.append([("🔌 Отключить там и подключить здесь",
                             f"freeacc:{busy_acc.id}:{tenant_id}")])
                rows.append([("⬅️ Меню", "menu")])
            text = (
                f"🚫 Номер <b>{_e(phone)}</b> уже подключён в другой компании.\n\n"
                "Один номер можно привязать только к одной компании: "
                f"{PLATFORM_TITLES[platform]} держит на номер одно «связанное устройство», "
                "и две привязки будут постоянно выбивать друг друга — перестанет "
                "работать и там, и здесь.\n\n"
            )
            text += ("Это ваш номер в другой вашей конторе — можно перенести его сюда "
                     "прямо отсюда:" if can_detach else
                     "Возьмите отдельный номер для этой компании — или отключите его в той.")
            await msg.answer(text, reply_markup=_kb(rows) if rows else _main_menu())
            return
        # Живой аккаунт не переводим в «ждём код» — иначе брошенное переподключение
        # оставляло бы рабочий номер нерабочим до конца логина.
        if acc.status != AccountStatus.active:
            await repo.set_account_status(s, acc.id, AccountStatus.awaiting_code)
        aid = acc.id
    await state.update_data(account_id=aid, phone=phone)

    # ⚠️ НОМЕР УЖЕ РАБОТАЕТ — спрашиваем, прежде чем ломать рабочую сессию.
    #
    # Разбор 10.08. Выше специально не переводили живой аккаунт в «ждём код»,
    # но защита была фиктивной: ENGINE.max_begin_login останавливает воркер и
    # УДАЛЯЕТ рабочую папку сессии (rmtree) ДО того, как новый вход удался.
    # То есть человек набрал свой же, уже работающий номер, не дошёл до кода —
    # и рассылка по этому номеру молча встала: в базе active, а сессии нет.
    # Для WhatsApp то же самое: повторная привязка перевыпускает устройство.
    if platform in (Platform.max, Platform.whatsapp):
        try:
            from app.engine.manager import ENGINE
            already_live = ENGINE.account_live(aid, platform)
        except Exception:
            already_live = False
        if already_live:
            await msg.answer(
                f"✅ Номер <b>{_e(phone)}</b> уже подключён и <b>сейчас работает</b> — "
                f"рассылка по нему идёт.\n\n"
                "Переподключение оборвёт рабочую сессию: если вы не доведёте вход "
                "до конца, номер перестанет рассылать, пока не привяжете заново.\n\n"
                "Переподключать нужно, только если канал реально сломался.",
                reply_markup=_kb([
                    [("⚠️ Да, переподключить", f"reconn:{aid}")],
                    [("⬅️ Отмена, всё работает", "menu")],
                ]))
            return

    await _begin_platform_login(msg, state, tenant_id, aid, phone, platform)


async def _begin_platform_login(msg, state: FSMContext, tenant_id: int,
                                aid: int, phone: str, platform: Platform):
    """Запуск входа для конкретной платформы. Вынесено из connect_got_phone,
    чтобы этот же путь переиспользовало подтверждение переподключения живого
    номера (reconn:) — без дублирования логики логина."""
    if platform == Platform.whatsapp:
        # ВЫБОР СПОСОБА ПРИВЯЗКИ. По умолчанию предлагаем QR: у WhatsApp это ДРУГОЙ
        # путь регистрации устройства, и когда 8-значный код упирается в отказ
        # сервера (405 Connection Failure) — QR в тот же момент выдаётся штатно.
        await state.clear()
        await msg.answer(
            "📱 <b>Как привязать WhatsApp?</b>\n\n"
            "<b>По QR-коду</b> — надёжнее: я пришлю картинку, вы наведёте на неё "
            "телефон. Работает даже когда привязка по коду срывается.\n\n"
            "<b>Кодом</b> — 8 символов, вводятся в приложении вручную.",
            reply_markup=_kb([
                [("📷 По QR-коду (рекомендую)", f"wamode:qr:{aid}")],
                [("🔢 Кодом из 8 символов", f"wamode:code:{aid}")],
                [("⬅️ Отмена", "menu")],
            ]))
        return

    if platform == Platform.max:
        # --- Боевой MAX-логин (через движок) ---
        from app.engine.manager import ENGINE
        from app.engine import max_adapter as mx
        step, err = await ENGINE.max_begin_login(tenant_id, aid, phone, is_source=True)
        if step == mx.LoginStep.NEED_CODE:
            await state.set_state(Connect.code)
            await msg.answer("📩 MAX отправил код подтверждения на этот номер. Введите его сюда.")
        elif step == mx.LoginStep.DONE:
            await _finish_login(msg, state, tenant_id, aid, "MAX")
        else:
            await state.clear()
            await msg.answer(f"Не удалось начать вход в MAX.\n\n{_e(mx.humanize_error(err))}",
                             reply_markup=_main_menu())
        return

    # --- Боевой Telegram-логин: два способа на выбор ---
    # QR надёжнее: код, набранный в чате Telegram, сервер часто аннулирует
    # («Telegram остановил вход»), а QR просто сканируется с телефона.
    await msg.answer(
        "Как войти в Telegram?\n\n"
        "📷 <b>По QR-коду</b> — проще и надёжнее: покажу QR, отсканируете его "
        "с телефона за 10 секунд.\n"
        "💬 <b>Кодом</b> — Telegram пришлёт код, введёте его сюда (строго с "
        "пробелами между цифр, иначе Telegram его аннулирует).",
        reply_markup=_kb([
            [("📷 По QR-коду (рекомендую)", "tgm:qr")],
            [("💬 Кодом из Telegram", "tgm:code")],
        ]),
    )


@router.callback_query(F.data.startswith("reconn:"))
async def cb_reconnect_live(cb: CallbackQuery, state: FSMContext, tenant_id: int):
    """Владелец подтвердил переподключение УЖЕ РАБОТАЮЩЕГО номера."""
    try:
        aid = int(cb.data.split(":")[1])
    except (ValueError, IndexError):
        await cb.answer("Не понял, какой номер", show_alert=True)
        return
    from app.models import Account
    async with get_session() as s:
        acc = await s.get(Account, aid)
        if acc is None or acc.tenant_id != tenant_id:   # защита от подделки id
            acc = None
        if acc is not None:
            phone, platform = acc.phone, acc.platform
    if acc is None:
        await cb.answer("Аккаунт не найден", show_alert=True)
        return
    await state.update_data(account_id=aid, phone=phone, platform=platform.value)
    await cb.answer("Переподключаю…")
    await _begin_platform_login(cb.message, state, tenant_id, aid, phone, platform)


@router.callback_query(F.data.startswith("freeacc:"))
async def cb_free_account_and_connect(cb: CallbackQuery, state: FSMContext, tenant_id: int):
    """Самообслуживаемый перенос номера между СВОИМИ конторами (просьба 06.08):
    показана только если человек управляет обеими — отключает номер в старой
    конторе и сразу подключает в текущей, без похода в другой кабинет руками."""
    try:
        _, busy_aid_s, target_tid_s = cb.data.split(":")
        busy_aid, target_tid = int(busy_aid_s), int(target_tid_s)
    except (ValueError, IndexError):
        await cb.answer(); return
    if target_tid != tenant_id:
        # Кнопка нажата не в том кабинете, для которого была показана (открыл
        # другой кабинет в другой вкладке) — не пытаемся угадать, что делать.
        await cb.answer("Эта кнопка была показана для другого кабинета — откройте "
                        "«📱 Подключить аккаунт» здесь заново.", show_alert=True)
        return
    from app.models import Account
    async with get_session() as s:
        busy_acc = await s.get(Account, busy_aid)
        if busy_acc is None:
            await cb.answer("Этот номер уже отключён где-то ещё.", show_alert=True)
            return
        # ПОВТОРНАЯ проверка прав ПРЯМО СЕЙЧАС — не доверяем, что доступ не
        # изменился с момента, когда показали кнопку (могли выйти из команды).
        allowed = await repo.can_manage_tenant(s, busy_acc.tenant_id, cb.from_user.id)
        if not allowed:
            await cb.answer("Нет прав отключить этот номер.", show_alert=True)
            return
        phone, platform = busy_acc.phone, busy_acc.platform
    await cb.answer()
    await cb.message.answer("⏳ Отключаю номер из прежней конторы…")
    from app.engine.manager import ENGINE
    # unlink_account, а НЕ stop_account: для WhatsApp надо снять привязанное
    # устройство на стороне WhatsApp, иначе в «Связанных устройствах» на телефоне
    # копится призрак на КАЖДЫЙ перенос номера. Лимит устройств (обычно 4)
    # выедается, WhatsApp вышибает живые сессии, и владельцу летят пуши
    # «Синхронизация ... завершена» (разбор 06.08).
    unlink_res = await ENGINE.unlink_account(busy_aid)
    async with get_session() as s:
        await repo.remove_account(s, busy_aid)
    if platform == Platform.whatsapp and not unlink_res.get("logged_out"):
        # Честно предупреждаем: локально почистили, но на телефоне запись осталась.
        # Молчать нельзя — именно копящиеся призраки и ломают привязку следующий раз.
        await cb.message.answer(
            "✅ Отключено там. \n\n"
            "⚠️ Снять старое устройство на стороне WhatsApp не удалось (сессия была "
            "уже неживой). Зайдите на телефоне в <b>WhatsApp → Связанные устройства</b> "
            "и удалите лишние записи «Google Chrome (Ubuntu)» — иначе WhatsApp упрётся "
            "в лимит устройств и начнёт сбрасывать подключение.\n\nПодключаю здесь…")
    else:
        await cb.message.answer("✅ Отключено там (устройство снято и на телефоне). "
                                "Подключаю здесь…")
    await state.update_data(platform=platform.value)
    # manager_id ЯВНО = cb.from_user.id (человек, нажавший кнопку) — НЕ полагаемся
    # на дефолт внутри _do_connect_phone: cb.message.from_user был бы самим ботом.
    await _do_connect_phone(cb.message, state, tenant_id, phone, manager_id=cb.from_user.id)


def _qr_png(url: str) -> bytes:
    """QR-картинка для tg://login-ссылки (qrcode + Pillow, всё локально)."""
    import io
    import qrcode
    img = qrcode.make(url, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


_QR_CAPTION = (
    "📷 <b>Вход в Telegram по QR-коду</b>\n\n"
    "На телефоне: Telegram → Настройки → <b>Устройства</b> → "
    "«Подключить устройство» → наведите камеру на этот QR.\n\n"
    "QR обновляется сам, пока вы не войдёте. Жду скан…"
)


@router.callback_query(F.data == "tgm:code")
async def tg_method_code(cb: CallbackQuery, state: FSMContext, tenant_id: int):
    """Классический вход кодом (старый путь, оставлен как второй способ)."""
    data = await state.get_data()
    aid, phone = data.get("account_id"), data.get("phone")
    if not aid or not phone:
        await cb.answer()
        await cb.message.answer("Сессия подключения истекла. Нажмите «📱 Подключить "
                                "аккаунт» → Telegram заново.", reply_markup=_main_menu())
        return
    await cb.answer("Отправляю код…")
    from app.engine import telegram_adapter as tg
    # Переключение QR→код: гасим фоновый QR-цикл, чтобы он не дёргал наш новый
    # клиент кода и не слал ложную «сессия истекла» посреди ввода кода.
    old = _QR_TASKS.pop(aid, None)
    if old and not old.done():
        old.cancel()
        try:
            await old
        except (asyncio.CancelledError, Exception):
            pass
    res = await tg.begin_login(aid, phone)
    if res.step == tg.LoginStep.NEED_CODE:
        await state.set_state(Connect.code)
        await cb.message.answer(
            "📩 Код отправлен в Telegram на этот номер.\n\n"
            "⚠️ <b>Важно:</b> введите его <b>сразу</b> (код живёт пару минут) и "
            "обязательно <b>с пробелами между цифр</b> — например <code>1 2 3 4 5</code>.\n"
            "Если написать цифры подряд, Telegram распознает «утечку кода» и "
            "аннулирует его."
        )
    elif res.step == tg.LoginStep.DONE:
        await _finish_tg_login(cb.message, state, tenant_id, aid, res.session)
    else:
        await state.clear()
        await cb.message.answer(f"Не удалось начать вход: {_e(res.error)}",
                                reply_markup=_main_menu())


@router.callback_query(F.data == "tgm:qr")
async def tg_method_qr(cb: CallbackQuery, state: FSMContext, tenant_id: int):
    """Вход по QR: показываем картинку и фоном ждём скан (токен обновляем сами)."""
    data = await state.get_data()
    aid = data.get("account_id")
    if not aid:
        await cb.answer()
        await cb.message.answer("Сессия подключения истекла. Нажмите «📱 Подключить "
                                "аккаунт» → Telegram заново.", reply_markup=_main_menu())
        return
    await cb.answer("Готовлю QR…")
    from app.engine import telegram_adapter as tg
    res = await tg.begin_qr_login(aid)
    if res.step != tg.LoginStep.NEED_SCAN:
        await state.clear()
        await cb.message.answer(f"Не удалось подготовить QR-вход: {_e(res.error)}",
                                reply_markup=_main_menu())
        return
    from aiogram.types import BufferedInputFile
    qr_msg = await cb.message.answer_photo(
        BufferedInputFile(_qr_png(res.qr_url), "tg_qr.png"), caption=_QR_CAPTION)
    # Состояние снимаем (чужой текст в чат ничего не сломает), данные аккаунта
    # остаются в FSM-данных — 2FA-ветка вернёт state, когда QR отсканируют.
    await state.set_state(None)
    # Повторный тап по «QR» перевыпускает логин — старый цикл ожидания обязан
    # умереть, иначе два цикла ждут ОДИН QR наперегонки и второй ломает вход.
    old = _QR_TASKS.pop(aid, None)
    if old and not old.done():
        old.cancel()
    _QR_TASKS[aid] = asyncio.create_task(
        _qr_wait_loop(cb.message, state, tenant_id, aid, qr_msg, res.gen))


_QR_TASKS: dict[int, asyncio.Task] = {}


async def _qr_wait_loop(msg: Message, state: FSMContext, tenant_id: int,
                        aid: int, qr_msg: Message, gen: int = 0):
    """Обёртка фонового ожидания: при отмене (перевыпуск QR) убирает свою
    картинку и снимает себя из реестра активных циклов."""
    try:
        await _qr_wait_steps(msg, state, tenant_id, aid, qr_msg, gen)
    except asyncio.CancelledError:
        try:
            await qr_msg.delete()
        except Exception:
            pass
        raise
    finally:
        if _QR_TASKS.get(aid) is asyncio.current_task():
            _QR_TASKS.pop(aid, None)


async def _qr_wait_steps(msg: Message, state: FSMContext, tenant_id: int,
                         aid: int, qr_msg: Message, gen: int = 0):
    """Фон: ждём скан QR, по таймауту токена перевыпускаем картинку (~5 минут),
    дальше честно говорим, что QR истёк."""
    from app.engine import telegram_adapter as tg
    refreshes = 0
    while True:
        res = await tg.wait_qr(aid, gen, 25)
        if res.step == tg.LoginStep.SUPERSEDED:
            # Нас заменили (пользователь переключился на код / перевыпустил QR).
            # Тихо уходим: убираем свою картинку, НИЧЕГО не пишем и не трогаем
            # чужой клиент — это делает уже новый способ входа.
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
            await _finish_tg_login(msg, state, tenant_id, aid, res.session)
            return
        if res.step == tg.LoginStep.NEED_2FA:
            try:
                await qr_msg.delete()
            except Exception:
                pass
            await state.update_data(account_id=aid, platform=Platform.telegram.value)
            await state.set_state(Connect.twofa)
            await msg.answer("✅ QR отсканирован!\n\nНа аккаунте включён "
                             "<b>облачный пароль (2FA)</b>. Пришлите его сюда.")
            return
        if res.step == tg.LoginStep.NEED_SCAN:
            refreshes += 1
            if refreshes > 12:  # ~5 минут — дальше держать клиента нет смысла
                await tg._drop_login(aid, disconnect=True)
                try:
                    await qr_msg.delete()
                except Exception:
                    pass
                await msg.answer("⏳ QR-код истёк (никто не отсканировал за 5 минут). "
                                 "Нажмите «📱 Подключить аккаунт» → Telegram ещё раз.",
                                 reply_markup=_main_menu())
                return
            from aiogram.types import BufferedInputFile, InputMediaPhoto
            try:
                await qr_msg.edit_media(InputMediaPhoto(
                    media=BufferedInputFile(_qr_png(res.qr_url), "tg_qr.png"),
                    caption=_QR_CAPTION))
            except Exception:
                pass  # не смогли обновить картинку — старый токен уже мёртв,
                      # следующий круг перевыпустит ещё раз
            continue
        # ERROR
        try:
            await qr_msg.delete()
        except Exception:
            pass
        await msg.answer(f"Не удалось войти по QR: {_e(res.error)}.\nПопробуйте ещё раз "
                         "или войдите кодом.", reply_markup=_main_menu())
        return


@router.message(Connect.code, F.text)
async def connect_got_code(msg: Message, state: FSMContext, tenant_id: int):
    code = msg.text.strip().replace(" ", "").replace("-", "")
    if not code.isdigit():
        await msg.answer("Код — это цифры из мессенджера. Введите ещё раз.")
        return
    data = await state.get_data()
    aid = data.get("account_id")
    platform = Platform(data["platform"])
    try:
        await msg.delete()  # прячем код из чата
    except Exception:
        pass

    if platform == Platform.max:
        from app.engine.manager import ENGINE
        from app.engine import max_adapter as mx
        step, err = await ENGINE.max_submit_code(aid, code)
        if step == mx.LoginStep.NEED_2FA:
            await state.set_state(Connect.twofa)
            await msg.answer("На аккаунте MAX включён <b>облачный пароль (2FA)</b>. Пришлите его.")
        elif step == mx.LoginStep.DONE:
            await _finish_login(msg, state, tenant_id, aid, "MAX")
        else:
            await msg.answer(f"{_e(mx.humanize_error(err))}\n\n"
                             "Введите код ещё раз или начните подключение заново.")
        return

    from app.engine import telegram_adapter as tg
    res = await tg.submit_code(aid, code)
    if res.step == tg.LoginStep.NEED_2FA:
        await state.set_state(Connect.twofa)
        await msg.answer("На аккаунте включён <b>облачный пароль (2FA)</b>. Пришлите его.")
    elif res.step == tg.LoginStep.DONE:
        await _finish_tg_login(msg, state, tenant_id, aid, res.session)
    elif _tg_session_lost(res.error):
        # СЕССИЯ ЛОГИНА ПОТЕРЯНА («сессия логина истекла, начните заново») —
        # это НЕ то же самое, что «код истёк»: контекст входа на стороне адаптера
        # уничтожен, переотправлять код НЕКУДА, помогает только начать заново.
        # Раньше эта ветка не срабатывала вообще: проверяли подстроку «истёк»
        # (через «ё»), а адаптер отдаёт «истеклА» (через «е»). Не совпадало,
        # управление уходило в общий else, состояние Connect.code НЕ снималось,
        # кнопок не было — человек вводил код по кругу и получал один и тот же
        # ответ. Выхода из этого экрана не существовало.
        await state.clear()
        await msg.answer(
            "⌛ Сессия входа истекла — Telegram закрыл её, пока вводился код.\n\n"
            "Это нормально, просто начните заново. Совет: код приходит в сам "
            "Telegram, и если ввести его как есть, Telegram его аннулирует — "
            "вводите <b>с пробелами между цифр</b> (<code>1 2 3 4 5</code>) "
            "или входите по QR, там кода нет вовсе.",
            reply_markup=_kb([[("📱 Подключить заново", "connect")],
                              [("⬅️ В меню", "menu")]]))
    elif _tg_code_expired(res.error):
        # Telegram аннулировал сам КОД (истёк или «засветился» в чате) — контекст
        # входа жив, поэтому просто шлём новый код.
        again = await tg.resend_code(aid)
        if again.step == tg.LoginStep.NEED_CODE:
            await msg.answer(
                "⚠️ Код истёк. Отправил <b>новый</b> код в Telegram.\n"
                "Введите его <b>сразу</b> и обязательно <b>с пробелами между цифр</b> "
                "(например <code>1 2 3 4 5</code>) — иначе Telegram снова его аннулирует."
            )
        else:
            await state.clear()
            await msg.answer(f"Не удалось переотправить код: {_e(again.error)}.\n\n"
                             "Начните подключение заново.",
                             reply_markup=_kb([[("📱 Подключить заново", "connect")],
                                               [("⬅️ В меню", "menu")]]))
    else:
        # СЧЁТЧИК ПОПЫТОК — как на шаге 2FA (там он был, здесь его не было вовсе:
        # при любой непонятной ошибке человек мог вводить код бесконечно).
        attempts = int(data.get("code_attempts", 0)) + 1
        if attempts >= 3:
            await state.clear()
            await msg.answer(
                f"❌ Код не принят три раза подряд: {_e(res.error)}\n\n"
                "Начните заново — или войдите по QR-коду, это надёжнее: "
                "код никуда не отправляется, и Telegram его не аннулирует.",
                reply_markup=_kb([[("📱 Подключить заново", "connect")],
                                  [("⬅️ В меню", "menu")]]))
            return
        await state.update_data(code_attempts=attempts)
        await state.set_state(Connect.code)
        await msg.answer(f"Ошибка: {_e(res.error)} (попытка {attempts} из 3).\n"
                         "Введите код ещё раз — <b>с пробелами между цифр</b>.")


@router.message(Connect.twofa, F.text)
async def connect_got_2fa(msg: Message, state: FSMContext, tenant_id: int):
    password = msg.text.strip()
    data = await state.get_data()
    aid = data.get("account_id")
    platform = Platform(data["platform"])
    try:
        await msg.delete()  # прячем пароль из чата
    except Exception:
        pass

    if platform == Platform.max:
        from app.engine.manager import ENGINE
        from app.engine import max_adapter as mx
        step, err = await ENGINE.max_submit_password(aid, password)
        if step == mx.LoginStep.DONE:
            async with get_session() as s:
                await repo.set_account_secret(s, aid, cloud_password=password)
            await _finish_login(msg, state, tenant_id, aid, "MAX")
            return
        # Не удалось. Различаем «неверный пароль» (можно повторить) и «сессия входа
        # умерла» (ERROR — повторять бессмысленно). После 3 попыток вход СБРАСЫВАЕМ,
        # чтобы клиент не застревал в вечном «пришлите пароль ещё раз».
        attempts = int(data.get("twofa_attempts", 0)) + 1
        dead = (step == mx.LoginStep.ERROR)
        if dead or attempts >= 3:
            await state.clear()
            await msg.answer(
                f"❌ Вход в MAX не удался.\n{_e(mx.humanize_error(err))}\n\n"
                "Начните заново: «📱 Подключить аккаунт» → MAX → номер → новый код.\n"
                "Если не выходит — нажмите «❓ Помощь».",
                reply_markup=_main_menu())
            return
        await state.update_data(twofa_attempts=attempts)
        await state.set_state(Connect.twofa)
        await msg.answer(f"Пароль не подошёл (попытка {attempts} из 3). "
                         "Пришлите облачный пароль ещё раз.")
        return

    from app.engine import telegram_adapter as tg
    res = await tg.submit_password(aid, password)
    if res.step == tg.LoginStep.DONE:
        async with get_session() as s:
            await repo.set_account_secret(s, aid, cloud_password=password)
        await _finish_tg_login(msg, state, tenant_id, aid, res.session)
        return
    attempts = int(data.get("twofa_attempts", 0)) + 1
    if attempts >= 3 or "истекла" in (res.error or "").lower():
        await state.clear()
        await msg.answer(
            f"❌ Вход в Telegram не удался: {_e(res.error)}\n\n"
            "Начните заново: «📱 Подключить аккаунт» → Telegram. "
            "Если не выходит — «❓ Помощь».",
            reply_markup=_main_menu())
        return
    await state.update_data(twofa_attempts=attempts)
    await state.set_state(Connect.twofa)
    await msg.answer(f"Пароль не подошёл (попытка {attempts} из 3). "
                     "Пришлите облачный пароль ещё раз.")


async def _finish_tg_login(msg, state, tenant_id: int, account_id: int, session: str):
    """Логин удался: шифруем сессию, активируем аккаунт, поднимаем воркер."""
    from app.engine import telegram_adapter as _ta
    async with get_session() as s:
        await repo.set_account_secret(s, account_id, session=session)
        await repo.set_account_status(s, account_id, AccountStatus.active)
        # ЗАФИКСИРОВАТЬ УСТРОЙСТВО в момент логина — тем же профилем, с которым
        # сессия реально авторизовалась. Дальше воркер берёт его из базы и не
        # пересчитывает: иначе правка формулы в коде меняла бы «модель телефона»
        # у всех живых аккаунтов разом (так и вышло 17.08).
        await repo.set_device_fp(
            s, account_id, _ta.dump_device_fp(_ta._device_profile(account_id)))
    await state.clear()
    # поднять движок для тенанта (слушатель источника + готовность рассылать)
    started = 0
    try:
        from app.engine.manager import ENGINE
        # ДО start_tenant: Telegram поднимается общим путём (_start_tenant_tg), и
        # авто-подбор групп оттуда не знает, что это настоящее подключение, а не
        # рядовой рестарт. Без пометки человек не получил бы ответа «группы
        # разложены / чатов не нашлось» вовсе.
        ENGINE.mark_fresh_login(account_id)
        started = await ENGINE.start_tenant(tenant_id)
        # ПЕРЕПОДКЛЮЧЕНИЕ УЖЕ ЖИВОГО НОМЕРА. _start_tenant_tg для аккаунта,
        # который уже есть в реестре воркеров, уходит в `continue` и авто-подбор
        # НЕ спавнит вовсе — то есть при повторной привязке («канал сломался,
        # привяжу заново») человек не получил бы обещанного «напишу, когда будет
        # готово» никогда. Спавним явно; повторный запуск безопасен — внутри
        # стоит защита от параллельного прогона по тому же аккаунту.
        if account_id in getattr(ENGINE, "_tg_workers", {}):
            ENGINE._spawn(ENGINE.auto_import_on_connect(
                tenant_id, Platform.telegram, account_id, fresh=True))
    except Exception as e:
        log.warning("не удалось поднять движок тенанта %s: %s", tenant_id, e)
    await msg.answer(
        "✅ Telegram-аккаунт подключён и работает!\n"
        f"Активных аккаунтов в работе: {started}.\n\n"
        "🤖 Рассылка с него пока НЕ идёт — сортируем группы этого аккаунта по "
        "категориям спецтехники, вручную ничего делать не нужно. Обычно занимает "
        "меньше минуты — напишу отдельным сообщением, когда будет готово.\n"
        "Проверить/поправить можно в «Группы и категории» → «🔍 Проверить и поправить».",
        reply_markup=_main_menu(),
    )


@router.callback_query(F.data.startswith("wamode:"))
async def wa_mode_pick(cb: CallbackQuery, state: FSMContext, tenant_id: int):
    """Выбран способ привязки WhatsApp: QR-картинкой или кодом из 8 символов."""
    from aiogram.types import BufferedInputFile
    from app.models import Account
    _, mode, aid_s = cb.data.split(":", 2)
    aid = int(aid_s)
    await state.clear()
    async with get_session() as s:
        acc = await s.get(Account, aid)
        # ЗАЩИТА ОТ ПОДДЕЛКИ id в callback_data — такая же, как в cb_reconnect_live
        # и grp_role_card. Здесь её забыли: id прилетает от клиента, а объект
        # грузился без сверки владельца, и нажатие «wamode:code:<чужой id>»
        # запускало перепривязку ЧУЖОГО номера из своего кабинета — с показом
        # кода привязки и обрывом живой сессии соседней конторы.
        if acc is None or acc.tenant_id != tenant_id:
            await cb.answer("Аккаунт не найден", show_alert=True)
            return
    phone = acc.phone
    await cb.answer()
    wait = await cb.message.answer("⏳ Связываюсь с WhatsApp…")
    from app.engine.manager import ENGINE
    res = await ENGINE.wa_begin_login(tenant_id, aid, phone, mode=mode)
    try:
        await wait.delete()
    except Exception:
        pass
    if not res or res.get("error"):
        await cb.message.answer(
            f"Не удалось начать привязку WhatsApp: {_e(res.get('error') if res else 'нет ответа')}",
            reply_markup=_main_menu())
        return
    if res.get("connected"):
        # Воркер отвечает «этот аккаунт уже подключён». Раньше здесь стоял ТОЛЬКО
        # _finish_login — он ставит статус active в БД и всё. А регистрация канала
        # в движке (реестр _wa_workers, _acc_tenant, снятие dormant, авто-подбор
        # групп) живёт в manager.wa_finalize, и её пропускали.
        #
        # Чем это било: _wa_health_check выкидывает залипший аккаунт из _wa_workers
        # (manager.py). Клиент жмёт «привязать заново», worker.js отвечает
        # connected:true (сокет-то живой), бот радостно рапортует «подключён и
        # работает» — а движок про этот канал не знает, и КАЖДАЯ заявка даёт
        # «📬 Доставлено: 0 из N» без объяснения причины.
        from app.engine.manager import ENGINE
        try:
            await ENGINE.wa_finalize(tenant_id, aid, timeout=15)
        except Exception as e:
            log.warning("wa_finalize после «уже подключён» (acc=%s): %s", aid, e)
        await _finish_login(cb.message, state, tenant_id, aid, "WhatsApp")
        return

    if mode == "qr":
        qr = res.get("qr") or ""
        if not qr:
            await cb.message.answer(
                "WhatsApp не отдал QR-код. Попробуйте ещё раз или привяжите кодом.",
                reply_markup=_kb([[("🔢 Попробовать кодом", f"wamode:code:{aid}")],
                                  [("⬅️ Назад", "menu")]]))
            return
        qr_msg = await cb.message.answer_photo(
            BufferedInputFile(_qr_png(qr), "wa_qr.png"),
            caption=("📷 <b>Наведите телефон на этот QR</b>\n\n"
                     "WhatsApp → Настройки → <b>Связанные устройства</b> → "
                     "«Привязать устройство» → сканируйте.\n\n"
                     "Картинка сама обновляется, пока вы не отсканируете."))
        old = _WAQR_TASKS.pop(aid, None)
        if old:
            old.cancel()
        _WAQR_TASKS[aid] = asyncio.create_task(
            _wa_qr_loop(cb.message, tenant_id, aid, qr_msg, qr))
        return

    code = res.get("code", "")
    pretty = "-".join(code[i:i+4] for i in range(0, len(code), 4)) if code else "—"
    await cb.message.answer(
        f"📱 <b>Код привязки WhatsApp: <code>{pretty}</code></b>\n\n"
        "На телефоне: WhatsApp → Настройки → <b>Связанные устройства</b> → "
        "«Привязать устройство» → <b>«Привязать по номеру телефона»</b> → введите код выше.\n\n"
        "Жду подключения…")
    asyncio.create_task(_wa_wait(cb.message, tenant_id, aid))


_WAQR_TASKS: dict[int, asyncio.Task] = {}


async def _wa_qr_loop(msg, tenant_id: int, account_id: int, qr_msg, shown: str):
    """Держать картинку QR свежей, пока человек не отсканирует.

    WhatsApp перевыпускает QR каждые ~20 секунд: показывать протухший — значит
    гарантированно получить «QR недействителен». Каждые 5с спрашиваем воркер и
    перерисовываем картинку, если строка сменилась."""
    from app.engine.manager import ENGINE
    from aiogram.types import InputMediaPhoto, BufferedInputFile
    try:
        for _ in range(60):                       # ~5 минут
            await asyncio.sleep(5)
            if await ENGINE.wa_is_connected(account_id):
                break
            fresh = await ENGINE.wa_qr(account_id)
            if fresh and fresh != shown:
                shown = fresh
                try:
                    await qr_msg.edit_media(InputMediaPhoto(
                        media=BufferedInputFile(_qr_png(fresh), "wa_qr.png"),
                        caption=("📷 <b>Наведите телефон на этот QR</b>\n\n"
                                 "WhatsApp → Настройки → <b>Связанные устройства</b> → "
                                 "«Привязать устройство» → сканируйте.")))
                except Exception:
                    pass                          # не изменилось / сообщение удалено
        await _wa_wait(msg, tenant_id, account_id)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.warning("WA QR-цикл упал: %s", e)
    finally:
        if _WAQR_TASKS.get(account_id) is asyncio.current_task():
            _WAQR_TASKS.pop(account_id, None)


async def _wa_wait(msg, tenant_id: int, account_id: int):
    """Фоновое ожидание подключения WhatsApp после ввода кода клиентом."""
    from app.engine.manager import ENGINE
    connected = await ENGINE.wa_finalize(tenant_id, account_id, timeout=180)
    if connected:
        async with get_session() as s:
            await repo.set_account_status(s, account_id, AccountStatus.active)
        await msg.answer(
            "✅ WhatsApp подключён и работает!\n\n"
            "🤖 Рассылка с него пока НЕ идёт — сортируем группы этого аккаунта по "
            "категориям спецтехники. У WhatsApp названия групп приходят постепенно, "
            "это обычно занимает несколько минут — напишу отдельным сообщением, "
            "когда будет готово. Проверить/поправить: «Группы и категории» → "
            "«🔍 Проверить и поправить».\n\n"
            "ℹ️ <b>Первые сутки WhatsApp будет переподключаться чаще обычного</b> — "
            "это нормально, он докачивает историю чатов и «притирает» новое устройство. "
            "Бот поднимает связь сам, привязывать номер заново не нужно. "
            "Через день связь станет ровной.",
            reply_markup=_main_menu(),
        )
    else:
        await msg.answer(
            "⏳ Не дождался подключения WhatsApp. Если не успели ввести код — "
            "нажмите «Подключить аккаунт» → WhatsApp ещё раз, придёт новый код.",
            reply_markup=_main_menu(),
        )


async def _finish_login(msg, state, tenant_id: int, account_id: int, platform_title: str):
    """Финал логина для каналов, где воркер уже поднят движком (MAX). Сессия у
    адаптера/на диске — помечаем аккаунт активным."""
    async with get_session() as s:
        await repo.set_account_status(s, account_id, AccountStatus.active)
    await state.clear()
    await msg.answer(
        f"✅ {platform_title}-аккаунт подключён и работает!\n\n"
        "🤖 Рассылка с него пока НЕ идёт — сортируем группы этого аккаунта по "
        "категориям спецтехники, вручную ничего делать не нужно. Обычно занимает "
        "меньше минуты — напишу отдельным сообщением, когда будет готово.",
        reply_markup=_main_menu(),
    )


# ------------------------------ чат-источник ---------------------------------
SOURCE_HELP = (
    "🎯 <b>Чат-источник заявок</b> — группа, куда менеджеры пишут заявки с "
    "хештегом <code>#заявка</code>.\n\n"
    "Как узнать её ID:\n"
    "1) Добавьте в эту группу нашего помощника (или перешлите оттуда любое "
    "сообщение сюда).\n"
    "2) Мы определим ID автоматически.\n\n"
    "Либо, если знаете ID, пришлите его числом (напр. <code>-73134611118804</code>)."
)


@router.callback_query(F.data == "source")
async def source_start(cb: CallbackQuery, state: FSMContext, tenant_id: int, is_owner: bool = True):
    await state.clear()
    from app import config as _cfg
    async with get_session() as s:
        accounts = await repo.list_accounts(s, tenant_id)
        sources = await repo.list_sources(s, tenant_id)
    # Слушать чат-источник умеют MAX, Telegram и (если включён) WhatsApp. WhatsApp
    # по умолчанию выключен (нестабильный линк → пуш-спам): не предлагаем его и не
    # показываем WhatsApp-источники — работаем на Telegram/MAX.
    LISTEN = ([Platform.max, Platform.telegram] +
              ([Platform.whatsapp] if _cfg.WHATSAPP_ENABLED else []))
    if not _cfg.WHATSAPP_ENABLED:
        sources = [sc for sc in sources if sc.platform != Platform.whatsapp]
    active_plats = [a.platform for a in accounts
                    if a.status == AccountStatus.active and a.platform in LISTEN]
    plat_live = {a.platform for a in accounts if a.status == AccountStatus.active}

    if not active_plats and not sources:
        await cb.message.answer(
            "Сначала подключите аккаунт <b>MAX</b>, <b>Telegram</b> или <b>WhatsApp</b> — "
            "с него бот будет ловить заявки с тегом <code>#заявка</code>.",
            reply_markup=_main_menu())
        await cb.answer()
        return

    lines = ["🎯 <b>Чат-источник заявок</b> — группа, куда менеджеры пишут заявки с "
             "<code>#заявка</code>.\n"]
    # ПОКАЗЫВАЕМ ТЕКУЩИЙ источник (название/ID/платформа), а не молча предлагаем
    # создать заново. Если аккаунт источника отвалился — предупреждаем ЯВНО, что
    # заявки оттуда сейчас не ловятся.
    if sources:
        lines.append("<b>Ваши источники сейчас:</b>")
        for sc in sources:
            live = sc.platform in plat_live
            warn = ("" if live else
                    f"\n      ⚠️ {PLATFORM_TITLES[sc.platform]} отключён — заявки отсюда "
                    f"СЕЙЧАС НЕ ловятся, переподключите аккаунт («📱 Подключить аккаунт»).")
            lines.append(f"  {'🟢' if live else '🔴'} {PLATFORM_TITLES[sc.platform]}: "
                         f"<b>{_e(sc.title) or '—'}</b>\n      ID <code>{sc.chat_id}</code>{warn}")
        lines.append("\n<b>Присоединитесь</b> к группе заявок по ссылке ниже." if not is_owner
                     else "\nМожно <b>перейти</b> в уже созданную группу, добавить ещё "
                          "источник или заменить существующий:")
    elif is_owner:
        lines.append("Проще всего — я <b>сам создам</b> группу «{Компания} · незакрытые "
                     "заявки», а вы добавите туда менеджеров по ссылке.\n"
                     "Либо укажите ID уже существующей группы вручную.")
    else:
        # Сотрудник, а группы ещё нет — создаёт её ТОЛЬКО владелец.
        lines.append("Группу заявок создаёт <b>владелец</b>. Как только он её создаст — "
                     "здесь появится ссылка, и вы к ней присоединитесь.")

    rows = []
    # ССЫЛКИ-ПЕРЕХОДЫ в уже созданные группы — видят ВСЕ (сотрудник присоединяется).
    for sc in sources:
        if sc.invite_link:
            nm = _e(sc.title)[:26] or PLATFORM_TITLES[sc.platform]
            label = f"🔗 Присоединиться: «{nm}»" if not is_owner else f"🔗 Перейти в «{nm}»"
            rows.append([(label, sc.invite_link)])
    # СОЗДАВАТЬ / МЕНЯТЬ источник может ТОЛЬКО ВЛАДЕЛЕЦ — иначе сотрудники наплодят
    # дубли групп-источников. Сотрудник только присоединяется по ссылке.
    if is_owner:
        seen = set()
        for p in active_plats:
            if p in seen:
                continue
            seen.add(p)
            if p == Platform.telegram:
                rows.append([("🔗 Подключить группу по ссылке", f"srclink:{p.value}")])
            rows.append([(f"📋 Выбрать из групп {PLATFORM_TITLES[p]}", f"srcpick:{p.value}:0")])
            rows.append([(f"🆕 Создать новую группу в {PLATFORM_TITLES[p]}", f"srccreate:{p.value}")])
        rows.append([("✍️ Указать ID вручную", "srcmanual")])
    rows.append([("⬅️ Назад", "menu")])
    await cb.message.answer("\n".join(lines), reply_markup=_kb(rows))
    await cb.answer()


@router.callback_query(F.data.startswith("srclink:"))
async def source_link_start(cb: CallbackQuery, state: FSMContext):
    platform = Platform(cb.data.split(":", 1)[1])
    await state.set_state(SourceFSM.link)
    await state.update_data(link_platform=platform.value)
    await cb.message.answer(
        "🔗 Пришлите <b>ссылку-приглашение</b> на вашу группу-источник "
        "(<code>t.me/+…</code>, <code>t.me/joinchat/…</code> или <code>@username</code>).\n\n"
        "Аккаунт сам зайдёт в неё и начнёт ловить сообщения с <code>#заявка</code> — "
        "добавлять его вручную не нужно.")
    await cb.answer()


@router.message(SourceFSM.link, F.text)
async def source_link_got(msg: Message, state: FSMContext, tenant_id: int):
    data = await state.get_data()
    platform = Platform(data.get("link_platform", "telegram"))
    invite = (msg.text or "").strip()
    await state.clear()
    if "t.me/" not in invite and "@" not in invite and "telegram.me/" not in invite:
        await msg.answer("Это не похоже на ссылку-приглашение. Пришлите ссылку вида "
                         "<code>https://t.me/+AbCd…</code> или <code>@username</code>.",
                         reply_markup=_main_menu())
        return
    await msg.answer("🔗 Захожу в группу по ссылке…")
    from app.engine.manager import ENGINE
    try:
        res = await ENGINE.join_source_by_link(tenant_id, platform, invite)
    except Exception as e:
        await msg.answer(
            f"Не удалось зайти по ссылке: {_e(str(e))}\n"
            "Проверьте, что ссылка действующая и не исчерпан лимит переходов, и пришлите снова. "
            "Либо добавьте номер в группу вручную и выберите её кнопкой «📋 Выбрать из групп».",
            reply_markup=_main_menu())
        return
    if not res or not res.get("chat_id"):
        await msg.answer(
            "Не получилось зайти по ссылке — нет подключённого Telegram-аккаунта или "
            "ссылка недействительна. Подключите Telegram-номер и повторите.",
            reply_markup=_main_menu())
        return
    await msg.answer(
        f"✅ Зашёл в группу <b>{_e(res.get('title')) or res['chat_id']}</b> и назначил её "
        f"чатом-источником.\nТеперь любое сообщение с <code>#заявка</code> там уйдёт в рассылку.",
        reply_markup=_main_menu())


@router.callback_query(F.data.startswith("srccreate:"))
async def source_create(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    if not is_owner:
        await cb.answer("Группу-источник создаёт только владелец", show_alert=True); return
    platform = Platform(cb.data.split(":", 1)[1])
    # НЕ плодим группы: если источник этой платформы уже создан — ведём в него, а
    # не создаём новый (частая жалоба — «предлагает создать, хотя группа уже есть»).
    async with get_session() as s:
        existing = next((sc for sc in await repo.list_sources(s, tenant_id)
                         if sc.platform == platform), None)
    if existing:
        rows = []
        if existing.invite_link:
            rows.append([("🔗 Перейти в группу", existing.invite_link)])
        rows.append([("🆕 Всё равно создать новую", f"srccreatenew:{platform.value}")])
        rows.append([("⬅️ Назад", "source")])
        await cb.message.answer(
            f"У вас уже есть группа-источник {PLATFORM_TITLES[platform]}: "
            f"<b>{_e(existing.title) or existing.chat_id}</b>.\n"
            f"{'Перейдите в неё кнопкой ниже' if existing.invite_link else 'Откройте её в приложении'} — "
            f"новую создавать не нужно.",
            reply_markup=_kb(rows))
        await cb.answer()
        return
    await cb.answer()
    await _create_source_now(cb.message, tenant_id, platform)


@router.callback_query(F.data.startswith("srccreatenew:"))
async def source_create_force(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    """«Всё равно создать новую» — принудительно создаёт группу, минуя проверку
    существующей (на случай, если старая группа реально не нужна). Только владелец."""
    if not is_owner:
        await cb.answer("Группу-источник создаёт только владелец", show_alert=True); return
    platform = Platform(cb.data.split(":", 1)[1])
    await cb.answer()
    await _create_source_now(cb.message, tenant_id, platform)


async def _create_source_now(target, tenant_id: int, platform: Platform):
    """Создать группу-источник и назначить её источником. Показывает кнопку перехода."""
    await target.answer(f"Создаю группу-источник в {PLATFORM_TITLES[platform]}…")
    try:
        from app.engine.manager import ENGINE
        res = await ENGINE.create_source_group(tenant_id, platform)
    except Exception as e:
        log.exception("create_source_group err")
        await target.answer(f"Не удалось создать группу: {_e(str(e))}", reply_markup=_main_menu())
        return
    if not res:
        await target.answer(
            f"Не удалось создать группу в {PLATFORM_TITLES[platform]} автоматически. "
            "Создайте группу вручную в приложении и пришлите её ID кнопкой «Указать ID вручную».",
            reply_markup=_main_menu())
        return
    invite = res.get("invite", "")
    rows = ([[("🔗 Перейти в группу и добавить менеджеров", invite)]] if invite else [])
    rows.append([("⬅️ Меню", "menu")])
    tail = "" if invite else "\n\nОткройте группу в приложении и добавьте туда своих менеджеров."
    await target.answer(
        f"✅ Создана группа <b>{_e(res['title'])}</b> (ID <code>{res['chat_id']}</code>) "
        f"и назначена источником.\n"
        f"Теперь любое сообщение с <code>#заявка</code> в ней уйдёт в рассылку.{tail}",
        reply_markup=_kb(rows),
    )


@router.callback_query(F.data == "srcmanual")
async def source_manual(cb: CallbackQuery, state: FSMContext):
    await state.set_state(SourceFSM.chat_id)
    await cb.message.answer(SOURCE_HELP)
    await cb.answer()


# кэш списка групп для выбора источника: (tenant_id, platform) -> [ {group_id,title} ]
_SRC_CACHE: dict = {}


@router.callback_query(F.data.startswith("srcpick:"))
async def source_pick(cb: CallbackQuery, tenant_id: int):
    _, platform_v, page_s = cb.data.split(":")
    await _render_source_pick(cb, tenant_id, platform_v, int(page_s))


async def _render_source_pick(cb: CallbackQuery, tenant_id: int, platform_v: str, page: int):
    platform = Platform(platform_v)
    key = (tenant_id, platform_v)
    if page == 0 or key not in _SRC_CACHE:
        await cb.answer("Загружаю ваши группы…")
        from app.engine.manager import ENGINE
        groups = await ENGINE.account_groups(tenant_id, platform)
        _SRC_CACHE[key] = groups
    else:
        groups = _SRC_CACHE.get(key, [])
        await cb.answer()
    if not groups:
        await cb.message.answer(
            f"Не удалось получить список групп {PLATFORM_TITLES[platform]}. "
            "Убедитесь, что аккаунт подключён, или укажите ID вручную.",
            reply_markup=_main_menu())
        return
    pages = max(1, (len(groups) + _PAGE - 1) // _PAGE)
    page = max(0, min(page, pages - 1))
    chunk = groups[page * _PAGE:(page + 1) * _PAGE]
    rows = []
    for i, g in enumerate(chunk, start=page * _PAGE):
        title = (g.get("title") or g.get("group_id"))[:32]
        rows.append([(f"{_PLAT_EMOJI.get(platform,'')} {title}", f"srcset:{platform_v}:{i}")])
    nav = []
    if page > 0:
        nav.append(("◀️", f"srcpickpage:{platform_v}:{page-1}"))
    nav.append((f"{page+1}/{pages}", "noop"))
    if page < pages - 1:
        nav.append(("▶️", f"srcpickpage:{platform_v}:{page+1}"))
    rows.append(nav)
    rows.append([("⬅️ Назад", "source")])
    text = f"Выберите группу-источник {PLATFORM_TITLES[platform]} (откуда идут заявки с #заявка):"
    await _safe_edit(cb, text, _kb(rows))


@router.callback_query(F.data.startswith("srcpickpage:"))
async def source_pick_page(cb: CallbackQuery, tenant_id: int):
    """Листание страниц. Раньше здесь присваивалось cb.data — но модели aiogram v3
    неизменяемы (pydantic frozen), и кнопка «▶️» падала с ошибкой. Теперь рендер
    вызывается напрямую параметрами."""
    _, platform_v, page_s = cb.data.split(":")
    await _render_source_pick(cb, tenant_id, platform_v, int(page_s))


@router.callback_query(F.data.startswith("srcset:"))
async def source_set(cb: CallbackQuery, tenant_id: int):
    _, platform_v, idx_s = cb.data.split(":")
    platform = Platform(platform_v)
    idx = int(idx_s)
    groups = _SRC_CACHE.get((tenant_id, platform_v), [])
    if idx >= len(groups):
        await cb.answer("Список устарел, откройте заново", show_alert=True)
        return
    g = groups[idx]
    gid, title = g.get("group_id"), (g.get("title") or "")
    from app.engine.manager import ENGINE
    await ENGINE.set_source_chat(tenant_id, platform, gid, title or f"Источник {PLATFORM_TITLES[platform]}")
    await cb.message.answer(
        f"✅ Источник задан: <b>{title or gid}</b> ({PLATFORM_TITLES[platform]}, ID <code>{gid}</code>).\n"
        "Теперь заявки с <code>#заявка</code> из этой группы уйдут в рассылку.",
        reply_markup=_main_menu(),
    )
    await cb.answer("Источник задан ✅")


# ------------------------------ чат отчётов ----------------------------------
@router.callback_query(F.data == "report")
async def report_start(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    async with get_session() as s:
        accounts = await repo.list_accounts(s, tenant_id)
        rc = await repo.get_report_chat(s, tenant_id)
    active_plats, seen, rows = [], set(), []
    # ПЕРЕЙТИ/присоединиться в уже созданную группу отчётов — видят все.
    if rc and rc.invite_link:
        lab = "🔗 Присоединиться к отчётам" if not is_owner else f"🔗 Перейти в «{_e(rc.title)[:26] or 'отчёты'}»"
        rows.append([(lab, rc.invite_link)])
    # СОЗДАВАТЬ отчётную группу может ТОЛЬКО ВЛАДЕЛЕЦ (иначе сотрудники наплодят групп).
    if is_owner:
        for a in accounts:
            if a.status == AccountStatus.active and a.platform not in seen:
                seen.add(a.platform); active_plats.append(a.platform)
                label = ("🆕 Создать отчётную группу" if not rc else "🆕 Создать другую")
                rows.append([(f"{label} в {PLATFORM_TITLES[a.platform]}", f"repcreate:{a.platform.value}")])
    rows.append([("⬅️ Назад", "menu")])
    cur = (f"\n\n<b>Сейчас:</b> {_e(rc.title) or rc.chat_id} "
           f"(ID <code>{rc.chat_id}</code>)" if rc else "")
    if not rc and not is_owner:
        # Сотрудник, а группы отчётов ещё нет — создаёт её только владелец.
        await cb.message.answer(
            "📋 <b>Чат отчётов</b> ещё не создан. Его создаёт <b>владелец</b> — "
            "как только он это сделает, здесь появится ссылка для присоединения.",
            reply_markup=_main_menu())
        await cb.answer(); return
    if not active_plats and not rc:
        await cb.message.answer("Сначала подключите аккаунт.", reply_markup=_main_menu())
        await cb.answer(); return
    await cb.message.answer(
        "📋 <b>Чат отчётов</b> — отдельная группа, куда после каждой заявки падает "
        "сводка: что и в сколько групп ушло + текст (как в Арконе).\n\n"
        "Создам её за вас — добавите туда себя/руководителя." + cur,
        reply_markup=_kb(rows),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("repcreate:"))
async def report_create(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    if not is_owner:
        await cb.answer("Отчётную группу создаёт только владелец", show_alert=True); return
    platform = Platform(cb.data.split(":", 1)[1])
    await cb.message.answer(f"Создаю отчётную группу в {PLATFORM_TITLES[platform]}…")
    await cb.answer()
    try:
        from app.engine.manager import ENGINE
        res = await ENGINE.create_report_group(tenant_id, platform)
    except Exception as e:
        log.exception("create_report_group err")
        await cb.message.answer(f"Не удалось: {e}", reply_markup=_main_menu()); return
    if not res:
        await cb.message.answer("Не удалось создать отчётную группу автоматически.",
                                reply_markup=_main_menu()); return
    invite = res.get("invite", "")
    rows = ([[("🔗 Перейти в группу и добавить людей", invite)]] if invite else [])
    rows.append([("⬅️ Меню", "menu")])
    tail = "" if invite else "\n\nОткройте группу в приложении и добавьте нужных людей."
    await cb.message.answer(
        f"✅ Отчётная группа <b>{_e(res['title'])}</b> создана. Сюда будут падать сводки "
        f"по каждой заявке.{tail}",
        reply_markup=_kb(rows),
    )


@router.message(SourceFSM.chat_id, F.forward_from_chat)
async def source_forward(msg: Message, state: FSMContext, tenant_id: int):
    chat = msg.forward_from_chat
    await _save_source(msg, state, tenant_id, str(chat.id), chat.title or "")


@router.message(SourceFSM.chat_id, F.text)
async def source_text(msg: Message, state: FSMContext, tenant_id: int):
    val = msg.text.strip()
    if not (val.lstrip("-").isdigit()):
        await msg.answer("Пришлите ID числом или перешлите сообщение из группы.")
        return
    await _save_source(msg, state, tenant_id, val, "")


async def _save_source(msg, state, tenant_id, chat_id, title, platform: Platform | None = None):
    """Сохранить чат-источник и ВЗВЕСТИ слушатель.

    Раньше платформа выводилась из аккаунтов с is_source, а его никто не выставлял —
    множество всегда пустое, поэтому для ЛЮБОГО тенанта подставлялся MAX. У чисто
    телеграмной конторы источник записывался с platform=max, слушатель Telegram
    оставался с пустым фильтром (FAIL-CLOSED) и заявки не ловились никогда, хотя бот
    рапортовал «сохранено». Плюс запись шла мимо движка (is_source не проставлялся).
    Теперь платформу берём из РЕАЛЬНО подключённых слушающих аккаунтов и сохраняем
    через ENGINE.set_source_chat (он же поднимет is_source и обновит воркеры).
    """
    async with get_session() as s:
        t = await repo.get_tenant(s, tenant_id)
        accounts = await repo.list_accounts(s, tenant_id)
        company = t.company_name if t else ""
    # слушать умеют MAX, Telegram и WhatsApp
    listening = [a.platform for a in accounts
                 if a.status == AccountStatus.active
                 and a.platform in (Platform.telegram, Platform.max, Platform.whatsapp)]
    if platform is None:
        if not listening:
            await state.clear()
            await msg.answer(
                "⚠️ Сначала подключите аккаунт <b>MAX</b>, <b>Telegram</b> или "
                "<b>WhatsApp</b> — с него бот ловит заявки с тегом <code>#заявка</code>.",
                reply_markup=_main_menu())
            return
        uniq = set(listening)
        if len(uniq) > 1:
            # не угадываем: спрашиваем, где именно лежит чат заявок
            await state.update_data(pending_source=str(chat_id), pending_title=title or "")
            btns = [("Ⓜ️ MAX", "srcplat:max"), ("✈️ Telegram", "srcplat:telegram"),
                    ("🟢 WhatsApp", "srcplat:whatsapp")]
            btns = [b for b in btns if Platform(b[1].split(":")[1]) in uniq]
            await msg.answer(
                f"В каком мессенджере находится этот чат (ID <code>{chat_id}</code>)?",
                reply_markup=_kb([btns, [("⬅️ Отмена", "menu")]]))
            return
        platform = listening[0]

    from app.engine.manager import ENGINE
    await ENGINE.set_source_chat(tenant_id, platform, str(chat_id),
                                 title or f"Незакрытые заявки {company}")
    await state.clear()
    await msg.answer(
        f"✅ Чат-источник сохранён: <b>{PLATFORM_TITLES[platform]}</b>, "
        f"ID <code>{chat_id}</code>.\nЗаявки с #заявка отсюда пойдут в рассылку.",
        reply_markup=_main_menu(),
    )


@router.callback_query(F.data.startswith("srcplat:"))
async def source_pick_platform(cb: CallbackQuery, state: FSMContext, tenant_id: int):
    """Клиент выбрал мессенджер для введённого вручную чата-источника."""
    platform = Platform(cb.data.split(":", 1)[1])
    data = await state.get_data()
    chat_id = data.get("pending_source")
    if not chat_id:
        await cb.answer("Данные устарели, начните заново", show_alert=True)
        return
    await cb.answer()
    await _save_source(cb.message, state, tenant_id, chat_id,
                       data.get("pending_title", ""), platform=platform)


# ------------------------------ группы/категории -----------------------------
@router.callback_query(F.data == "groups")
async def groups_menu(cb: CallbackQuery):
    await cb.message.answer(
        "🏷 Здесь вы добавляете <b>категории техники</b> (Манипулятор, Самосвал…) "
        "и привязываете к ним группы-получатели.\n\n"
        "Список рабочих чатов бот подтягивает <b>сам</b>: сразу при подключении "
        "аккаунта и потом раз в сутки — если вы вступите в новые группы, они "
        "появятся здесь без единого нажатия.",
        reply_markup=_kb([
            [("⭐ Базовые категории спецтехники", "cat_seed")],
            [("➕ Своя категория", "cat_add")],
            [("📄 Загрузить список категорий", "cat_bulk")],
            [("📋 Мои категории", "cat_list")],
            [("🔍 Проверить и поправить получателей", "grp_review")],
            [("🚫 Кому что слать (исключения)", "grp_roles")],
            [("🔗 Привязать группы к категориям", "grp_bind")],
            [("⬅️ Назад", "menu")],
        ]),
    )
    await cb.answer()


@router.callback_query(F.data == "cat_seed")
async def cat_seed(cb: CallbackQuery, tenant_id: int):
    async with get_session() as s:
        added = await repo.seed_default_categories(s, tenant_id)
        cats = await repo.list_categories(s, tenant_id)
    lines = "\n".join(f"• <b>{_e(c.name)}</b>: {_e(', '.join(c.keywords))}" for c in cats[:25])
    await cb.message.answer(
        f"⭐ Добавлено базовых категорий: {added}. Всего категорий: {len(cats)}.\n\n{lines}\n\n"
        "Дальше: «🔗 Привязать группы к категориям» (чаты бот подберёт сам).",
        reply_markup=_main_menu(),
    )
    await cb.answer()


@router.callback_query(F.data == "cat_bulk")
async def cat_bulk(cb: CallbackQuery, state: FSMContext):
    await state.set_state(CatFSM.bulk)
    await cb.message.answer(
        "📄 <b>Загрузка списка категорий</b>\n\n"
        "Пришлите список одним сообщением, <b>по одной категории на строку</b> в формате:\n"
        "<code>Название: слово1, слово2, слово3</code>\n\n"
        "Пример:\n"
        "<code>Манипулятор: манипулятор, кму, воровайка\n"
        "Самосвал: самосвал, щебень, песок\n"
        "Экскаватор: экскаватор, ковш</code>\n\n"
        "Слова после двоеточия — триггеры, по которым заявка попадёт в категорию. "
        "Можно без слов (тогда только по названию)."
    )
    await cb.answer()


@router.message(CatFSM.bulk, F.text)
async def cat_bulk_got(msg: Message, state: FSMContext, tenant_id: int):
    parsed: list[tuple[str, list[str]]] = []
    for line in msg.text.splitlines():
        line = line.strip()
        if not line:
            continue
        if ":" in line:
            name, _, kw = line.partition(":")
            kws = [k.strip() for k in kw.split(",") if k.strip()]
        else:
            name, kws = line, []
        if name.strip():
            parsed.append((name.strip(), kws))
    if not parsed:
        await msg.answer("Не разобрал ни одной строки. Формат: <code>Название: слово1, слово2</code>")
        return
    async with get_session() as s:
        added = await repo.bulk_add_categories(s, tenant_id, parsed)
        total = len(await repo.list_categories(s, tenant_id))
    await state.clear()
    await msg.answer(
        f"✅ Загружено категорий: {added} (всего {total}).\n"
        "Дальше привяжите к ним группы — «Привязать группы к категориям».",
        reply_markup=_main_menu(),
    )


async def _collect_groups(tenant_id: int) -> dict:
    """Подобрать рабочие чаты по всем каналам. Раньше это делала кнопка «Умный
    подбор групп»; кнопку убрали — подбор идёт сам (при подключении аккаунта,
    раз в сутки и при открытии пустого списка получателей). Функция осталась
    одна на всех вызывающих, чтобы поведение не разъехалось."""
    from app.engine.manager import ENGINE
    lines: list[str] = []
    tot = {"spec": 0, "common": 0, "dropped": 0, "added": 0}
    for platform, title in ((Platform.telegram, "Telegram"), (Platform.max, "MAX"),
                            (Platform.whatsapp, "WhatsApp")):
        try:
            st = await ENGINE.import_groups(tenant_id, platform)  # smart=True по умолчанию
        except Exception as e:
            log.warning("import %s err: %s", platform, e)
            st = {"added": 0, "spec": 0, "common": 0, "dropped": 0, "checked": 0}
        async with get_session() as s:
            total = len(await repo.list_groups(s, tenant_id, platform))
        for k in tot:
            tot[k] += st.get(k, 0)
        if total or st["checked"]:
            lines.append(
                f"• {title}: +{st['added']} рабочих "
                f"(по категориям {st['spec']}, общих {st['common']}), "
                f"личных пропущено {st['dropped']} — всего {total}")
    tot["lines"] = lines
    return tot


@router.callback_query(F.data == "cat_add")
async def cat_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(CatFSM.name)
    await cb.message.answer("Название категории (напр. <i>Манипулятор</i>):")
    await cb.answer()


@router.message(CatFSM.name, F.text)
async def cat_got_name(msg: Message, state: FSMContext):
    await state.update_data(cat_name=msg.text.strip())
    await state.set_state(CatFSM.keywords)
    await msg.answer(
        "Слова-триггеры через запятую (по ним заявка попадёт в эту категорию).\n"
        "<i>Напр.: манипулятор, кму, воровайка</i>"
    )


@router.message(CatFSM.keywords, F.text)
async def cat_got_keywords(msg: Message, state: FSMContext, tenant_id: int):
    data = await state.get_data()
    name = data.get("cat_name", "")
    kws = [k.strip() for k in msg.text.split(",") if k.strip()]
    async with get_session() as s:
        await repo.add_category(s, tenant_id, name, kws)
    await state.clear()
    await msg.answer(
        f"✅ Категория «{_e(name)}» добавлена ({len(kws)} слов-триггеров).",
        reply_markup=_main_menu(),
    )


@router.callback_query(F.data == "cat_list")
async def cat_list(cb: CallbackQuery, tenant_id: int):
    async with get_session() as s:
        cats = await repo.list_categories(s, tenant_id)
    if not cats:
        await cb.message.answer("Пока нет категорий. Добавьте первую.")
    else:
        lines = [f"• <b>{_e(c.name)}</b>: {_e(', '.join(c.keywords)) or '—'}" for c in cats]
        await cb.message.answer("Ваши категории:\n" + "\n".join(lines))
    await cb.answer()


# ------------------------ привязка групп к категориям ------------------------
_PLAT_EMOJI = {Platform.telegram: "✈️", Platform.max: "Ⓜ️", Platform.whatsapp: "🟢"}
_PAGE = 8


@router.callback_query(F.data == "grp_bind")
async def grp_bind(cb: CallbackQuery, tenant_id: int):
    async with get_session() as s:
        cats = await repo.list_categories(s, tenant_id)
        counts = {c.id: await repo.count_groups_in_category(s, tenant_id, c.id) for c in cats}
        # Считаем только те чаты, что реально участвуют в рассылке по категориям:
        # выключенные и спец-пулы попадали в «Всего групп» и завышали цифру, а на
        # экране привязки их нет — счётчик расходился со списком.
        total = len(_bindable(await repo.list_groups(s, tenant_id)))
    if not cats:
        await cb.message.answer("Сначала добавьте категории техники, потом привяжете к ним группы.")
        await cb.answer()
        return
    rows = [[(f"{c.name} ({counts[c.id]})", f"bindcat:{c.id}:0")] for c in cats]
    rows.append([("🆓 Чаты «свободная техника»", "freelist:0")])
    rows.append([("⬅️ Назад", "menu")])
    await cb.message.answer(
        f"🔗 Привязка групп к категориям. Всего групп: {total}.\n"
        "Выберите категорию — отметьте её группы галочками.\n"
        "Что не привязано — уходит в «общий пул» (шлётся в любую заявку добором).",
        reply_markup=_kb(rows),
    )
    await cb.answer()


def _bindable(groups: list) -> list:
    """Чаты, которым привязка категории вообще что-то даёт.

    Выключенные и спец-пулы (экипаж/ЧС/свободная техника) заявку по категории не
    получают НИКОГДА — rassылка их отфильтровывает. Показывать их на экране привязки
    значит предлагать человеку настройку, которая ничего не сделает: он ставит ✅ и
    ждёт доставки, а её не будет. Роль такого чата меняется в «Кому что слать».
    """
    return [g for g in groups
            if not getattr(g, "disabled", False)
            and not g.is_crew and not g.is_blacklist and not g.is_free_tech]


async def _render_bind_page(cb: CallbackQuery, tenant_id: int, cat_id: int, page: int):
    async with get_session() as s:
        cats = {c.id: c for c in await repo.list_categories(s, tenant_id)}
        all_groups = await repo.list_groups(s, tenant_id)
    groups = _bindable(all_groups)
    hidden = len(all_groups) - len(groups)
    cat = cats.get(cat_id)
    if not cat:
        await cb.message.answer("Категория не найдена.")
        return
    pages = max(1, (len(groups) + _PAGE - 1) // _PAGE)
    page = max(0, min(page, pages - 1))
    chunk = groups[page * _PAGE:(page + 1) * _PAGE]
    rows = []
    for g in chunk:
        # ✅ и для чата, где эта категория — одна из нескольких («ТРАЛЫ ШАЛАНДЫ»
        # привязан и к тралам, и к шаландам). Раньше такой чат показывался как
        # 🔒 «в другой категории», хотя заявки этого типа он получает.
        gcats = repo.group_cat_ids(g)
        mark = "✅" if cat_id in gcats else ("▫️" if not gcats else "🔒")
        title = (g.title or g.group_id)[:26]
        rows.append([(f"{mark} {_PLAT_EMOJI.get(g.platform,'')} {title}", f"bindtg:{cat_id}:{g.id}:{page}")])
    nav = []
    if page > 0:
        nav.append(("◀️", f"bindcat:{cat_id}:{page-1}"))
    nav.append((f"{page+1}/{pages}", "noop"))
    if page < pages - 1:
        nav.append(("▶️", f"bindcat:{cat_id}:{page+1}"))
    rows.append(nav)
    rows.append([("⬅️ К категориям", "grp_bind")])
    text = (f"Категория <b>{_e(cat.name)}</b>. ✅ — привязана, ▫️ — общий пул, "
            f"🔒 — в другой категории (нажмите, чтобы перенести сюда).")
    if hidden:
        # Молча спрятать чаты нельзя: человек будет искать пропавшую группу.
        text += (f"\n\n<i>Не показаны {hidden} чат(ов): выключенные и те, у кого своя "
                 f"роль (экипаж / ЧС / свободная техника) — заявку по категории они "
                 f"не получают. Роль меняется в «🚫 Кому что слать».</i>")
    await _safe_edit(cb, text, _kb(rows))


@router.callback_query(F.data.startswith("bindcat:"))
async def bind_cat(cb: CallbackQuery, tenant_id: int):
    _, cat_id, page = cb.data.split(":")
    await _render_bind_page(cb, tenant_id, int(cat_id), int(page))
    await cb.answer()


@router.callback_query(F.data.startswith("bindtg:"))
async def bind_toggle(cb: CallbackQuery, tenant_id: int):
    _, cat_id, gid, page = cb.data.split(":")
    async with get_session() as s:
        now = await repo.toggle_group_category(s, int(gid), int(cat_id), tenant_id=tenant_id)
    await _render_bind_page(cb, tenant_id, int(cat_id), int(page))
    await cb.answer("Привязано ✅" if now else "Убрано в общий пул")


@router.callback_query(F.data.startswith("freelist:"))
async def free_list(cb: CallbackQuery, tenant_id: int):
    page = int(cb.data.split(":")[1])
    await _render_free_page(cb, tenant_id, page)
    await cb.answer()


async def _render_free_page(cb: CallbackQuery, tenant_id: int, page: int):
    async with get_session() as s:
        all_groups = await repo.list_groups(s, tenant_id)
    # Выключенные и чужие спец-пулы (экипаж/ЧС) тут не место: пометить их 🆓 всё
    # равно нечем — роль взаимоисключающая, а выключенный чат не получает ничего.
    # Уже помеченные 🆓 показываем обязательно, иначе снять галочку было бы негде.
    groups = [g for g in all_groups
              if not getattr(g, "disabled", False)
              and (g.is_free_tech or (not g.is_crew and not g.is_blacklist))]
    pages = max(1, (len(groups) + _PAGE - 1) // _PAGE)
    page = max(0, min(page, pages - 1))
    chunk = groups[page * _PAGE:(page + 1) * _PAGE]
    rows = []
    for g in chunk:
        mark = "🆓" if g.is_free_tech else "▫️"
        title = (g.title or g.group_id)[:26]
        rows.append([(f"{mark} {_PLAT_EMOJI.get(g.platform,'')} {title}", f"freetg:{g.id}:{page}")])
    nav = []
    if page > 0:
        nav.append(("◀️", f"freelist:{page-1}"))
    nav.append((f"{page+1}/{pages}", "noop"))
    if page < pages - 1:
        nav.append(("▶️", f"freelist:{page+1}"))
    rows.append(nav)
    rows.append([("⬅️ К категориям", "grp_bind")])
    text = ("Отметьте 🆓 чаты «свободная техника» — туда пойдут сообщения с "
            "<code>#свободнаятехника</code> (и только они).")
    await _safe_edit(cb, text, _kb(rows))


@router.callback_query(F.data.startswith("freetg:"))
async def free_toggle(cb: CallbackQuery, tenant_id: int):
    _, gid, page = cb.data.split(":")
    async with get_session() as s:
        now = await repo.toggle_group_free(s, int(gid), tenant_id=tenant_id)
    await _render_free_page(cb, tenant_id, int(page))
    await cb.answer("Отмечено 🆓" if now else "Снято")


@router.callback_query(F.data == "noop")
async def _noop(cb: CallbackQuery):
    await cb.answer()


# ------------------------- настройки пейсинга (анти-бан) ----------------------
def _pause_label(sec: int) -> str:
    """«30 сек» / «2 мин» / «1 мин 30 сек» — пауза читается человеком, а не в секундах."""
    sec = max(0, int(sec))
    if sec == 0:
        return "без пауз"
    if sec < 60:
        return f"{sec} сек"
    m, s = divmod(sec, 60)
    return f"{m} мин" if s == 0 else f"{m} мин {s} сек"


async def _render_pacing(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    async with get_session() as s:
        bs, ps = await repo.get_send_pacing(s, tenant_id)
        tg = await repo.get_send_target(s, tenant_id)
        acfg = await repo.get_activity_settings(s, tenant_id)
        scope = await repo.get_send_target_scope(s, tenant_id)
        # Сколько номеров реально в работе — чтобы показать НАСТОЯЩИЙ объём
        # рассылки, а не абстрактное «20 на аккаунт». Владелец 17.08 был уверен,
        # что лимит общий, и не догадывался, что заявка уходит в ~134 чата.
        n_accs = len([a for a in await repo.list_accounts(s, tenant_id)
                      if a.status == AccountStatus.active])
    a_on = acfg["enabled"]
    a_prof, a_comm = acfg["active_min_profile"], acfg["active_min_common"]
    a_dead = acfg.get("dead_max_per_day", 0)
    tg_txt = "во все подходящие" if not tg else f"по <b>{tg}</b>"
    if bs and bs > 0:
        pause_txt = f"после каждых <b>{bs}</b> групп — пауза <b>{_pause_label(ps)}</b>"
    else:
        pause_txt = "без пауз (подряд)"
    ladder = acfg.get("ladder") or []
    if not a_on:
        act_txt = "выключен (порядок только по ротации)"
    elif ladder:
        steps = " → ".join(f"{v:g}" for v in ladder)
        act_txt = (f"лестница <b>{steps}</b> сообщ./сут. На каждой ступени сначала "
                   f"профильные чаты, потом общие — и только когда обе закончились, "
                   f"спускаемся ниже. Живой общий чат полезнее мёртвого профильного")
    else:
        act_txt = (f"сначала группы от <b>{a_prof}</b> сообщ./сут (профильные) и "
                   f"<b>{a_comm}</b> (общие), дальше по убыванию активности")
    dead_txt = ("мёртвые не отсеиваются" if not a_dead
                else f"НЕ шлём в чаты активностью меньше <b>{a_dead}</b> сообщ./сут")
    mode_txt = "по категориям (умный, всегда включён)"
    # РЕАЛЬНЫЙ объём заявки — цифрами, а не описанием. Именно непонимание этого
    # места привело к «я думал 20, а бот шлёт 134».
    if not tg:
        scope_txt = "во ВСЕ подходящие чаты (лимит не задан)"
    elif scope == "total":
        share = max(1, -(-tg // n_accs)) if n_accs else tg
        scope_txt = (f"<b>{tg}</b> чатов НА ЗАЯВКУ — поровну между номерами"
                     + (f" (по ~{share} на каждый из {n_accs})" if n_accs > 1 else ""))
    else:
        total = tg * n_accs if n_accs else tg
        scope_txt = (f"<b>{tg}</b> чатов НА КАЖДЫЙ номер"
                     + (f" — это до <b>{total}</b> сообщений на одну заявку "
                        f"({n_accs} номеров × {tg})" if n_accs > 1 else ""))
    head = (f"⚙️ <b>Настройки рассылки</b>\n\n"
            f"📣 Охват: по умолчанию заявка идёт только по чатам её автора. Чтобы "
            f"разослать ОДНУ заявку по чатам всей команды — тег <code>#общий</code> "
            f"(вам как владельцу доступен всегда; кому из сотрудников разрешить — "
            f"настраивается по каждому человеку отдельно в «👥 Команда»).\n"
            f"🎯 Подбор групп: {mode_txt}.\n"
            f"📊 Объём: {scope_txt}.\n"
            f"Пейсинг: {pause_txt}.\n"
            + ("Внутри пачки чаты идут подряд (3–12с, ритм каждый раз разный) — "
               "как когда пересылаешь сообщение сразу в несколько чатов руками, "
               "а отдыхаем между пачками.\n"
               if (bs and bs > 0 and ps > 0) else
               "Между сообщениями задержка 8–25с (анти-бан).\n")
            +
            f"🔥 Приоритет живым группам: {act_txt}.\n"
            f"🧹 Отсев: {dead_txt}.")

    def mark(active, val, label):
        return ("✅ " + label) if active == val else label
    rows = [
        [("— Групп на заявку —", "noop")],
        [(mark(tg, 3, "3"), "pace_t:3"), (mark(tg, 5, "5"), "pace_t:5"),
         (mark(tg, 10, "10"), "pace_t:10"), (mark(tg, 20, "20"), "pace_t:20")],
        [(mark(tg, 30, "30"), "pace_t:30"), (mark(tg, 50, "50"), "pace_t:50"),
         (mark(tg, 100, "100"), "pace_t:100"), (mark(tg, 200, "200"), "pace_t:200")],
        [(mark(tg, 0, "все"), "pace_t:0")],
        # Как считать это число, когда номеров несколько. Ровно то место, где
        # владелец думал «всего», а система считала «на каждый».
        [("— Это число: —", "noop")],
        [(mark(scope, "total", "🟰 всего на заявку"), "pace_sc:total"),
         (mark(scope, "per_account", "✖️ на каждый номер"), "pace_sc:per_account")],
        [("— Групп в пачке (потом пауза) —", "noop")],
        [(mark(bs, 0, "без пауз"), "pace_b:0"), (mark(bs, 5, "5"), "pace_b:5"),
         (mark(bs, 10, "10"), "pace_b:10"), (mark(bs, 30, "30"), "pace_b:30")],
        [("— Пауза между пачками —", "noop")],
        [(mark(ps, 15, "15 сек"), "pace_p:15"), (mark(ps, 30, "30 сек"), "pace_p:30"),
         (mark(ps, 60, "1 мин"), "pace_p:60"), (mark(ps, 120, "2 мин"), "pace_p:120")],
        [(mark(ps, 300, "5 мин"), "pace_p:300"), (mark(ps, 600, "10 мин"), "pace_p:600")],
        [(("✅ " if a_on else "") + "🔥 Приоритет активным группам", "pace_a:toggle")],
    ]
    lad_key = "-".join(f"{v:g}" for v in ladder) if ladder else "off"
    rows += [
        [("— Ступени активности (сообщ./сут) —", "noop")],
        [(mark(lad_key, "50-25-15", "50/25/15"), "pace_l:50-25-15"),
         (mark(lad_key, "100-50-25", "100/50/25"), "pace_l:100-50-25"),
         (mark(lad_key, "25-10", "25/10"), "pace_l:25-10"),
         (mark(lad_key, "off", "без ступеней"), "pace_l:off")],
    ]
    if not ladder:
        # При включённой лестнице эти два порога не участвуют — не показываем их,
        # чтобы человек не крутил ручки, которые ни на что не влияют.
        rows += [
            [("— Порог «живой» профильной, сообщ./сут —", "noop")],
            [(mark(a_prof, 20, "20"), "pace_ap:20"), (mark(a_prof, 50, "50"), "pace_ap:50"),
             (mark(a_prof, 100, "100"), "pace_ap:100")],
            [("— Порог «живой» общей, сообщ./сут —", "noop")],
            [(mark(a_comm, 50, "50"), "pace_ac:50"), (mark(a_comm, 100, "100"), "pace_ac:100"),
             (mark(a_comm, 200, "200"), "pace_ac:200")],
        ]
    rows += [
        [("— НЕ слать в мёртвые чаты (меньше N сообщ./сут) —", "noop")],
        [(mark(a_dead, 0, "не отсеивать"), "pace_ad:0"), (mark(a_dead, 3, "<3"), "pace_ad:3"),
         (mark(a_dead, 10, "<10"), "pace_ad:10"), (mark(a_dead, 20, "<20"), "pace_ad:20")],
    ]
    # Просьба 06.08: «умный подбор по категориям» теперь ВСЕГДА включён (не
    # тумблер) — see manager.py::smart=True в _dispatch_body. Переключателя тут
    # больше нет, режим упомянут выше в head текстом.
    rows.append([("⬅️ Назад", "menu")])
    await _safe_edit(cb, head, _kb(rows))


@router.callback_query(F.data == "pacing")
async def pacing(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    await _render_pacing(cb, tenant_id, is_owner=is_owner)
    await cb.answer()


@router.callback_query(F.data.startswith("pace_t:"))
async def pace_target(cb: CallbackQuery, tenant_id: int):
    n = int(cb.data.split(":")[1])
    async with get_session() as s:
        await repo.set_send_target(s, tenant_id, n)
    await _render_pacing(cb, tenant_id)
    await cb.answer("Во все группы" if n == 0 else f"{n} групп на заявку")


@router.callback_query(F.data.startswith("pace_sc:"))
async def pace_target_scope(cb: CallbackQuery, tenant_id: int):
    """Как считать «групп на заявку», когда номеров несколько: суммарно на
    заявку (поровну между номерами) или на каждый номер отдельно."""
    scope = cb.data.split(":", 1)[1]
    async with get_session() as s:
        await repo.set_send_target_scope(s, tenant_id, scope)
        tg = await repo.get_send_target(s, tenant_id)
        n_accs = len([a for a in await repo.list_accounts(s, tenant_id)
                      if a.status == AccountStatus.active])
    await _render_pacing(cb, tenant_id)
    if scope == "total":
        await cb.answer(f"Всего {tg} чатов на заявку — поровну между номерами")
    else:
        total = tg * n_accs if n_accs else tg
        await cb.answer(f"По {tg} на каждый номер — до {total} сообщений на заявку",
                        show_alert=n_accs > 2)


@router.callback_query(F.data == "pace_a:toggle")
async def pace_activity_toggle(cb: CallbackQuery, tenant_id: int):
    async with get_session() as s:
        cur = await repo.get_activity_settings(s, tenant_id)
        await repo.set_activity_settings(s, tenant_id, enabled=not cur["enabled"])
        now_on = not cur["enabled"]
    await _render_pacing(cb, tenant_id)
    await cb.answer("Приоритет активным включён" if now_on else "Приоритет выключен")


@router.callback_query(F.data.startswith("pace_l:"))
async def pace_ladder(cb: CallbackQuery, tenant_id: int):
    """Ступени активности: 50/25/15 значит «сначала чаты от 50 сообщений в сутки —
    профильные, потом общие; затем ступень 25; затем 15; затем всё остальное»."""
    raw = cb.data.split(":", 1)[1]
    value = "" if raw == "off" else raw.replace("-", ",")
    async with get_session() as s:
        await repo.set_activity_settings(s, tenant_id, ladder=value)
    await _render_pacing(cb, tenant_id)
    await cb.answer("Ступени выключены" if not value
                    else f"Ступени: {value.replace(',', ' → ')} сообщ./сут")


@router.callback_query(F.data.startswith("pace_ap:"))
async def pace_activity_profile(cb: CallbackQuery, tenant_id: int):
    n = int(cb.data.split(":")[1])
    async with get_session() as s:
        await repo.set_activity_settings(s, tenant_id, active_min_profile=n)
    await _render_pacing(cb, tenant_id)
    await cb.answer(f"Порог профильной: {n} сообщ./сут")


@router.callback_query(F.data.startswith("pace_ad:"))
async def pace_activity_dead(cb: CallbackQuery, tenant_id: int):
    """Отсев мёртвых чатов: не слать туда, где меньше N сообщений в сутки.
    Группы без накопленной статистики не отсеиваются (свежие не теряем)."""
    n = int(cb.data.split(":")[1])
    async with get_session() as s:
        await repo.set_activity_settings(s, tenant_id, dead_max_per_day=n)
    await _render_pacing(cb, tenant_id)
    await cb.answer("Мёртвые не отсеиваем" if n == 0 else f"Не слать, если меньше {n} сообщ./сут")


@router.callback_query(F.data.startswith("pace_ac:"))
async def pace_activity_common(cb: CallbackQuery, tenant_id: int):
    n = int(cb.data.split(":")[1])
    async with get_session() as s:
        await repo.set_activity_settings(s, tenant_id, active_min_common=n)
    await _render_pacing(cb, tenant_id)
    await cb.answer(f"Порог общей: {n} сообщ./сут")


@router.callback_query(F.data.startswith("pace_b:"))
async def pace_batch(cb: CallbackQuery, tenant_id: int):
    n = int(cb.data.split(":")[1])
    async with get_session() as s:
        _, ps = await repo.get_send_pacing(s, tenant_id)
        # если ставим пачку, а паузы 0 — дефолтим 30с, чтобы настройка имела смысл
        await repo.set_send_pacing(s, tenant_id, n, ps if ps > 0 else (30 if n > 0 else 0))
    await _render_pacing(cb, tenant_id)
    await cb.answer("Без пауз" if n == 0 else f"Пачка {n} групп")


@router.callback_query(F.data.startswith("pace_p:"))
async def pace_pause(cb: CallbackQuery, tenant_id: int):
    sec = int(cb.data.split(":")[1])        # в callback_data — СЕКУНДЫ
    async with get_session() as s:
        bs, _ = await repo.get_send_pacing(s, tenant_id)
        # пауза без размера пачки бессмысленна — дефолтим пачку 5 (столько чатов
        # WhatsApp разрешает в одной пересылке, дальше поведение выглядит машинным)
        await repo.set_send_pacing(s, tenant_id, bs if bs > 0 else 5, sec)
    await _render_pacing(cb, tenant_id)
    await cb.answer(f"Пауза {_pause_label(sec)}")


# ------------------- проверь и поправь получателей ---------------------------
# Кэш «пропущенных» групп-кандидатов на добавление (индексный доступ, т.к. WA-jid
# длинный и не влезает в callback_data). Ключ — tenant_id.
_addcache: dict = {}


def _cat_badge(g, cats: dict) -> str:
    if g.is_free_tech:
        return "🆓"
    # Показываем ВСЕ типы чата, а не только главный: у «Аренда Кранов, Автовышек,
    # Манипуляторов» их три, и владелец должен видеть, что чат берёт все три, —
    # иначе «Манипулятор» в списке читается как «остальное туда не уходит».
    ids = [i for i in ([g.category_id] if g.category_id else [])
           + sorted(repo.group_cat_ids(g) - ({g.category_id} if g.category_id else set()))
           if i in cats]
    if not ids:
        return "общ"
    if len(ids) == 1:
        return cats[ids[0]].name[:10]
    return f"{cats[ids[0]].name[:8]}+{len(ids) - 1}"


async def _render_review_page(cb: CallbackQuery, tenant_id: int, page: int):
    async with get_session() as s:
        groups = await repo.list_groups(s, tenant_id)
        cats = {c.id: c for c in await repo.list_categories(s, tenant_id)}
    pages = max(1, (len(groups) + _PAGE - 1) // _PAGE)
    page = max(0, min(page, pages - 1))
    chunk = groups[page * _PAGE:(page + 1) * _PAGE]
    rows = []
    for g in chunk:
        title = (g.title or g.group_id)[:22]
        if getattr(g, "disabled", False):
            # выключенные показываем отдельно и даём вернуть в рассылку одним тапом
            rows.append([(f"↩️ ВЫКЛ · {_PLAT_EMOJI.get(g.platform,'')} {title}",
                          f"revon:{g.id}:{page}")])
        else:
            rows.append([(f"❌ {_PLAT_EMOJI.get(g.platform,'')} [{_cat_badge(g, cats)}] {title}",
                          f"revdel:{g.id}:{page}")])
    nav = []
    if page > 0:
        nav.append(("◀️", f"revlist:{page-1}"))
    nav.append((f"{page+1}/{pages}", "noop"))
    if page < pages - 1:
        nav.append(("▶️", f"revlist:{page+1}"))
    if len(nav) > 1:
        rows.append(nav)
    rows.append([("➕ Добавить пропущенные", "revadd:0")])
    rows.append([("⬅️ Назад", "groups")])
    text = (f"🔍 <b>Получатели рассылки</b> — всего {len(groups)}.\n"
            "Нажми на группу, чтобы <b>убрать</b> её (если авто-фильтр ошибся и это "
            "личный/лишний чат). Заявки туда больше не пойдут.")
    await _safe_edit(cb, text, _kb(rows))


@router.callback_query(F.data == "grp_review")
async def grp_review(cb: CallbackQuery, tenant_id: int):
    async with get_session() as s:
        n = len(await repo.list_groups(s, tenant_id))
    if not n:
        # Кнопки ручного подбора больше нет — вместо отсылки к несуществующему
        # пункту меню подбираем прямо здесь. Человек открыл пустой список: это
        # ровно тот момент, когда он ждёт групп, а не инструкцию.
        await cb.answer("Читаю чаты аккаунтов…")
        wait = await cb.message.answer(
            "🔎 Список пуст — подбираю рабочие чаты из подключённых аккаунтов. "
            "Личные и корпоративные не трогаю, это займёт несколько секунд…")
        tot = await _collect_groups(tenant_id)
        async with get_session() as s:
            n = len(await repo.list_groups(s, tenant_id))
        if not n:
            await wait.edit_text(
                "Пока нечего показывать: ни один аккаунт не отдал список чатов.\n\n"
                "Обычно причина одна из двух:\n"
                "• аккаунт ещё не подключён — «📱 Подключить аккаунт»;\n"
                "• подключён только что: WhatsApp отдаёт названия групп постепенно, "
                "до получаса. Бот дособерёт их сам, заходите позже.",
                reply_markup=_main_menu())
            return
        await wait.edit_text(
            f"✅ Подобрал {n} рабочих чатов (по категориям {tot['spec']}, "
            f"общих {tot['common']}), личных отсеяно {tot['dropped']}. "
            "Личные чаты в рассылку НЕ попадут.")
    await _render_review_page(cb, tenant_id, 0)
    await cb.answer()


@router.callback_query(F.data.startswith("revlist:"))
async def rev_list(cb: CallbackQuery, tenant_id: int):
    await _render_review_page(cb, tenant_id, int(cb.data.split(":")[1]))
    await cb.answer()


@router.callback_query(F.data.startswith("revdel:"))
async def rev_del(cb: CallbackQuery, tenant_id: int):
    _, gid, page = cb.data.split(":")
    async with get_session() as s:
        ok = await repo.remove_group(s, int(gid), tenant_id=tenant_id)
    await _render_review_page(cb, tenant_id, int(page))
    await cb.answer("Убрана из рассылки ✅" if ok else "Не найдена")


@router.callback_query(F.data.startswith("revon:"))
async def rev_enable(cb: CallbackQuery, tenant_id: int):
    """Вернуть выключенную группу в рассылку (её выключил клиент или авто-отключение
    после 5 неудач подряд)."""
    _, gid, page = cb.data.split(":")
    async with get_session() as s:
        ok = await repo.enable_group(s, int(gid), tenant_id=tenant_id)
    await _render_review_page(cb, tenant_id, int(page))
    await cb.answer("Возвращена в рассылку ✅" if ok else "Не найдена")


# ------------------- роли получателей: кому что слать -------------------------
# Реальный инцидент: заявка на экскаватор-погрузчик улетела в чат «Экипаж
# (машинисты)» — внутренний чат конторы, где сидят СВОИ люди, а не заказчики.
# Авто-фильтр опознаёт такие чаты по названию, но название бывает любым
# («Наши», «Бригада 2», «Работяги»), поэтому нужна ручная пометка.
_ROLE_TITLE = {
    "normal": "📢 Обычный — заявки по технике",
    "crew":   "👷 Экипаж/машинисты — только #машинист",
    "chs":    "⛔ ЧС — только #чс",
    "free":   "🆓 Свободная техника — только #свободно",
}
_ROLE_BADGE = {"normal": "📢", "crew": "👷", "chs": "⛔", "free": "🆓"}

# ФИЛЬТР ПО РОЛИ. У живого клиента 661 чат — это 83 страницы по 8 штук. Найти
# среди них 130 универсальных (тех, что получают КАЖДУЮ заявку) перелистыванием
# невозможно, а именно они и создают риск: инцидент 10.08, когда траловый чат с
# флагом «универсальный» набрал катков с миксерами и админ выгнал наш номер.
# Теперь эти чаты открываются одной кнопкой.
_ROLE_FILTERS = {
    "all":  "Все",
    "uni":  "🌐 Универсальные",
    "crew": "👷 Машинисты",
    "chs":  "⛔ ЧС",
    "free": "🆓 Свободные",
}


def _pf(raw: str) -> tuple[int, str]:
    """'3' или '3|uni' → (3, 'uni'). Кнопки без фильтра (уже отрисованные в чате
    до обновления) продолжают работать и показывают полный список."""
    page, _, filt = (raw or "0").partition("|")
    try:
        p = int(page)
    except ValueError:
        p = 0
    return max(0, p), (filt if filt in _ROLE_FILTERS else "all")


def _match_filter(g, filt: str) -> bool:
    if filt == "all":
        return True
    role = repo.group_role(g)
    if filt == "uni":
        return role == "normal" and bool(g.is_universal)
    return role == filt


async def _render_roles_page(cb: CallbackQuery, tenant_id: int, page: int,
                             filt: str = "all"):
    async with get_session() as s:
        alive = [g for g in await repo.list_groups(s, tenant_id)
                 if not getattr(g, "disabled", False)]
    groups = [g for g in alive if _match_filter(g, filt)]
    counts = {k: sum(1 for g in alive if _match_filter(g, k)) for k in _ROLE_FILTERS}
    pages = max(1, (len(groups) + _PAGE - 1) // _PAGE)
    page = max(0, min(page, pages - 1))
    rows = []
    for g in groups[page * _PAGE:(page + 1) * _PAGE]:
        role = repo.group_role(g)
        badge = _ROLE_BADGE.get(role, "📢")
        if role == "normal" and g.is_universal:
            badge = "🌐"          # получает КАЖДУЮ заявку сверх профильных
        lock = "📌" if getattr(g, "role_locked", False) else ""
        title = (g.title or g.group_id)[:20]
        rows.append([(f"{badge}{lock} {_PLAT_EMOJI.get(g.platform,'')} {title}",
                      f"grole:{g.id}:{page}|{filt}")])
    nav = []
    if page > 0:
        nav.append(("◀️", f"grolist:{page-1}|{filt}"))
    nav.append((f"{page+1}/{pages}", "noop"))
    if page < pages - 1:
        nav.append(("▶️", f"grolist:{page+1}|{filt}"))
    if len(nav) > 1:
        rows.append(nav)
    # Кнопки-фильтры по две в ряд: с одной строкой на пять штук подписи обрезаются.
    # Пустые роли не показываем, но ТЕКУЩИЙ фильтр держим всегда: иначе, выключив
    # флаг у последнего универсального чата, человек остаётся на пустом экране, с
    # которого пропала и кнопка, объясняющая, где он находится.
    fkeys = [k for k in _ROLE_FILTERS if k == "all" or counts[k] or k == filt]
    for i in range(0, len(fkeys), 2):
        rows.append([
            ((("✅ " if k == filt else "") + f"{_ROLE_FILTERS[k]} ({counts[k]})"),
             f"grolist:0|{k}")
            for k in fkeys[i:i + 2]
        ])
    rows.append([("⬅️ Назад", "groups")])
    empty = ("\n\n<i>В этой группе чатов пока пусто.</i>" if not groups else "")
    await _safe_edit(
        cb,
        "🚫 <b>Кому что слать</b>\n\n"
        "По умолчанию чат получает заявки по своей категории. Если это "
        "<b>внутренний</b> чат — своих машинистов, ЧС или «свободная техника» — "
        "отметьте его, и обычные заявки туда ходить перестанут.\n\n"
        f"{_ROLE_BADGE['normal']} обычный · {_ROLE_BADGE['crew']} машинисты · "
        f"{_ROLE_BADGE['chs']} ЧС · {_ROLE_BADGE['free']} свободная техника · "
        "🌐 универсальный · 📌 задано вручную\n\n"
        f"Показаны: <b>{_ROLE_FILTERS[filt]}</b> — {len(groups)} шт."
        + ("\n\n🌐 <b>Универсальный</b> чат получает КАЖДУЮ заявку, а не только по "
           "своей теме. Если админ чата ругается на «не по теме» — выключите флаг "
           "в карточке чата." if filt == "uni" else "")
        + empty
        + "\n\nНажмите на чат, чтобы изменить.",
        _kb(rows))


@router.callback_query(F.data == "grp_roles")
async def grp_roles(cb: CallbackQuery, tenant_id: int):
    async with get_session() as s:
        n = len([g for g in await repo.list_groups(s, tenant_id)
                 if not getattr(g, "disabled", False)])
    if not n:
        await cb.message.answer(
            "Пока нет чатов-получателей — сначала подключите аккаунт, бот подтянет "
            "их сам. Посмотреть: «🔍 Проверить и поправить получателей».",
            reply_markup=_main_menu())
        await cb.answer()
        return
    await _render_roles_page(cb, tenant_id, 0)
    await cb.answer()


@router.callback_query(F.data.startswith("grolist:"))
async def grp_roles_page(cb: CallbackQuery, tenant_id: int):
    page, filt = _pf(cb.data.split(":")[1])
    await _render_roles_page(cb, tenant_id, page, filt)
    await cb.answer()


@router.callback_query(F.data.startswith("grole:"))
async def grp_role_card(cb: CallbackQuery, tenant_id: int):
    """Карточка одного чата: выбор роли + переключатель «универсальный»."""
    _, gid, raw = cb.data.split(":")
    page = raw                      # page|filt — несём фильтр дальше без разбора
    async with get_session() as s:
        g = await repo.get_group(s, int(gid))
        if g is None or g.tenant_id != tenant_id:   # защита от подделки id в callback
            g = None
        if g is not None:
            cur = repo.group_role(g)
            title, universal = (g.title or g.group_id), g.is_universal
            locked = getattr(g, "role_locked", False)
    if g is None:
        await cb.answer("Чат не найден — откройте список заново", show_alert=True)
        return
    rows = [[(("✅ " if cur == key else "") + text, f"groleset:{key}:{gid}:{page}")]
            for key, text in _ROLE_TITLE.items()]
    if cur == "normal":
        # Универсальный имеет смысл только для обычного чата: спец-пулы получают
        # свой тег и ничего сверх него (иначе «только #чс» перестало бы работать).
        rows.append([(("🌐 Универсальный: ВКЛ — получает все заявки" if universal
                       else "🌐 Универсальный: выкл"), f"grouni:{gid}:{page}")])
    # Своя ручка удаления, а НЕ общий revdel: тот возвращает на экран «получателей»,
    # где нумерация страниц другая (там показываются и выключенные) — человек
    # проваливался на чужую страницу чужого списка.
    rows.append([("🗑 Убрать из рассылки совсем", f"grodel:{gid}:{page}")])
    rows.append([("⬅️ К списку", f"grolist:{page}")])
    await _safe_edit(
        cb,
        f"🏷 <b>{_e(title[:60])}</b>\n\n"
        f"Сейчас: {_ROLE_TITLE[cur]}"
        + (" · 🌐 универсальный" if universal and cur == "normal" else "")
        + ("\n📌 роль задана вручную — авто-фильтр её больше не меняет" if locked else "")
        + "\n\nВыберите, что этот чат должен получать:",
        _kb(rows))
    await cb.answer()


@router.callback_query(F.data.startswith("groleset:"))
async def grp_role_set(cb: CallbackQuery, tenant_id: int):
    _, role, gid, raw = cb.data.split(":")
    async with get_session() as s:
        ok = await repo.set_group_role(s, int(gid), role, tenant_id=tenant_id)
    if not ok:
        await cb.answer("Не удалось изменить — откройте список заново", show_alert=True)
        return
    await cb.answer({"normal": "Обычный чат ✅", "crew": "Только #машинист ✅",
                     "chs": "Только #чс ✅", "free": "Только #свободно ✅"}[role])
    await _render_roles_page(cb, tenant_id, *_pf(raw))


@router.callback_query(F.data.startswith("grodel:"))
async def grp_role_del(cb: CallbackQuery, tenant_id: int):
    """Убрать чат из рассылки, оставаясь на экране ролей."""
    _, gid, raw = cb.data.split(":")
    async with get_session() as s:
        ok = await repo.remove_group(s, int(gid), tenant_id=tenant_id)
    await cb.answer("Убран из рассылки ✅" if ok else "Не найден")
    await _render_roles_page(cb, tenant_id, *_pf(raw))


@router.callback_query(F.data.startswith("grouni:"))
async def grp_role_universal(cb: CallbackQuery, tenant_id: int):
    _, gid, raw = cb.data.split(":")
    async with get_session() as s:
        now_on = await repo.toggle_group_universal(s, int(gid), tenant_id=tenant_id)
    await cb.answer("Универсальный: получает ВСЕ заявки ✅" if now_on
                    else "Универсальный выключен")
    await _render_roles_page(cb, tenant_id, *_pf(raw))


async def _render_addmissing(cb: CallbackQuery, tenant_id: int, page: int):
    """Показать группы аккаунтов, которых ещё НЕТ в получателях (можно добавить)."""
    from app.engine.manager import ENGINE
    cand = []  # (platform, group_id, title)
    for platform in (Platform.telegram, Platform.max, Platform.whatsapp):
        try:
            live = await ENGINE.account_groups(tenant_id, platform)
        except Exception:
            live = []
        if not live:
            continue
        async with get_session() as s:
            have = await repo.group_ids_set(s, tenant_id, platform)
        for g in live:
            gid = str(g.get("group_id"))
            if gid not in have:
                cand.append((platform, gid, g.get("title", "") or ""))
    # Ключ — стабильный токен от group_id, а НЕ позиция в списке: список
    # пересобирается при каждой отрисовке, и по индексу можно было добавить совсем
    # другую группу (список сдвинулся между показом и нажатием).
    import hashlib
    by_key = {hashlib.md5(f"{p.value}:{g}".encode()).hexdigest()[:12]: (p, g, t)
              for p, g, t in cand}
    _addcache[tenant_id] = by_key
    pages = max(1, (len(cand) + _PAGE - 1) // _PAGE)
    page = max(0, min(page, pages - 1))
    chunk = cand[page * _PAGE:(page + 1) * _PAGE]
    rows = []
    for platform, gid, title in chunk:
        key = hashlib.md5(f"{platform.value}:{gid}".encode()).hexdigest()[:12]
        rows.append([(f"➕ {_PLAT_EMOJI.get(platform,'')} {title[:24]}", f"revaddi:{key}:{page}")])
    nav = []
    if page > 0:
        nav.append(("◀️", f"revadd:{page-1}"))
    nav.append((f"{page+1}/{pages}", "noop"))
    if page < pages - 1:
        nav.append(("▶️", f"revadd:{page+1}"))
    if len(nav) > 1:
        rows.append(nav)
    rows.append([("⬅️ К получателям", "grp_review")])
    text = (f"➕ <b>Не в рассылке</b> — {len(cand)} групп аккаунтов, которых ещё нет в "
            "получателях. Нажми, чтобы добавить (в общий пул). Полезно, если авто-фильтр "
            "пропустил рабочий чат.")
    if not cand:
        text = "Все группы аккаунтов уже в получателях (или аккаунты не подключены)."
    await _safe_edit(cb, text, _kb(rows))


@router.callback_query(F.data.startswith("revadd:"))
async def rev_add(cb: CallbackQuery, tenant_id: int):
    await cb.answer("Читаю группы аккаунтов…")
    await _render_addmissing(cb, tenant_id, int(cb.data.split(":")[1]))


@router.callback_query(F.data.startswith("revaddi:"))
async def rev_add_one(cb: CallbackQuery, tenant_id: int):
    _, key, page = cb.data.split(":")
    cand = _addcache.get(tenant_id) or {}
    item = cand.get(key) if isinstance(cand, dict) else None
    if item:
        platform, gid, title = item
        async with get_session() as s:
            await repo.add_group(s, tenant_id, platform, gid, title, category_id=None)
        await cb.answer(f"Добавлена: {title[:30]} ✅")
    else:
        await cb.answer("Список устарел, открой заново")
    await _render_addmissing(cb, tenant_id, int(page))


# --------------------------------- статус ------------------------------------
@router.callback_query(F.data == "status")
async def status(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    async with get_session() as s:
        t = await repo.get_tenant(s, tenant_id)
        active = await repo.subscription_active(s, tenant_id)
        lifetime = await repo.is_lifetime(s, tenant_id)
        trial_left = await repo.trial_days_left(s, tenant_id)
        accounts = await repo.list_accounts(s, tenant_id)
        sources = await repo.list_sources(s, tenant_id)
        cats = await repo.list_categories(s, tenant_id)
        groups = await repo.list_groups(s, tenant_id)
        members = await repo.list_members(s, tenant_id)
    # Состояние берём У ДВИЖКА, а не из базы: флаг в базе остаётся «active» даже
    # когда воркер не поднялся (нет сессии на диске, протух токен) — владелец видел
    # «active» и не понимал, почему по каналу тишина. См. ENGINE.account_live.
    from app.engine.manager import ENGINE as _ENG
    # ПРИВАТНОСТЬ: сотрудник видит СВОИ номера, владелец — все.
    # Раньше экран печатал телефоны всей конторы любому члену команды: человек,
    # приглашённый по ссылке, получал список рабочих номеров коллег. Ему это не
    # нужно (он рассылает со своих), а утечка реальная — номера уходят вместе с
    # человеком, когда он уходит.
    _me = cb.from_user.id if cb.from_user else 0
    hidden_n = 0
    if not is_owner:
        mine = [a for a in accounts if a.manager_tg_id == _me]
        hidden_n = len(accounts) - len(mine)
        accounts = mine
    _acc_rows = []
    _dead_any = False
    for a in accounts:
        if a.status == AccountStatus.active:
            if _ENG.account_live(a.id, a.platform):
                mark = "🟢 в сети"
            else:
                mark = "🔴 не в сети — переподключите"
                _dead_any = True
        elif a.status == AccountStatus.awaiting_code:
            mark = "⏳ привязка не завершена"
        else:
            mark = f"⚠️ {a.status.value}"
        _acc_rows.append(f"  • {PLATFORM_TITLES[a.platform]} {a.phone} — {mark}")
    acc_lines = "\n".join(_acc_rows) or "  —"
    if hidden_n:
        acc_lines += (f"\n  <i>…и ещё {hidden_n} номер(ов) коллег — их видит "
                      f"только владелец.</i>")
    if _dead_any:
        acc_lines += ("\n\n🔴 По аккаунтам «не в сети» рассылка НЕ идёт. "
                      "Переподключить: «📱 Подключить аккаунт» → тот же мессенджер "
                      "и тот же номер.")
    from app.tenant.runner import MAIN_BOT_USERNAME
    pay_where = f" — продлите у @{MAIN_BOT_USERNAME}" if MAIN_BOT_USERNAME else ""
    if active and lifetime:
        sub_txt = "✅ бессрочная (оплачено)"
    elif active and trial_left:
        sub_txt = f"🎁 бесплатный период: осталось {trial_left} дн.{pay_where}"
    elif active:
        sub_txt = "✅ активна"
    else:
        sub_txt = f"⚠️ не активна — рассылка остановлена{pay_where}"
    await cb.message.answer(
        f"📊 <b>{_e(t.company_name)}</b>\n"
        f"Доступ: {sub_txt}\n"
        f"В команде: {len(members)} чел.\n\n"
        f"Аккаунты:\n{acc_lines}\n\n"
        f"Источников: {len(sources)} · Категорий: {len(cats)} · Групп: {len(groups)}",
        reply_markup=_main_menu(is_owner=is_owner),
    )
    await cb.answer()


# ------------------------------ команда кабинета -----------------------------
async def _render_team(target, tenant_id: int, bot):
    """Экран управления командой. target — message для .answer()."""
    from app import config as _cfg
    async with get_session() as s:
        t = await repo.get_tenant(s, tenant_id)
        members = await repo.list_members(s, tenant_id)
        invites = await repo.list_open_invites(s, tenant_id)
        seats = await repo.team_seats_left(s, tenant_id)
    lines = [f"👥 <b>Команда компании {_e(t.company_name) or '—'}</b>",
             f"Мест по тарифу: <b>{len(members)} из {_cfg.TEAM_LIMIT}</b>"
             + (f" (свободно {seats})" if seats else " — мест больше нет") + "\n"]
    if members:
        for m in members:
            role = "👑 владелец" if m.role == "owner" else "сотрудник"
            nm = _e(m.display_name) or f"id {m.tg_id}"
            common_mark = " · 🌐#общий разрешён" if m.role != "owner" and m.can_use_common_tag else ""
            lines.append(f"  • {nm} — {role}{common_mark}")
    else:
        lines.append("  • пока только вы")
    lines.append(
        "\nКаждый сотрудник подключает СВОЙ мессенджер и рассылает по СВОИМ чатам. "
        "Отдельно за сотрудников платить не нужно — подписка на всю контору.\n"
        "Тег <code>#общий</code> на заявке шлёт её по чатам ВСЕЙ команды — вам как "
        "владельцу доступен всегда, сотруднику — только если разрешите ниже.")
    if invites:
        lines.append(f"\n🔗 Действующих ссылок-приглашений: {len(invites)}")
    rows = [[("➕ Пригласить сотрудника", "team_invite")]] if seats else []
    # ОТЗЫВ ССЫЛКИ. Ссылка постоянная и многоразовая: её пересылают в рабочие
    # чаты, она утекает — и по ней в кабинет конторы заходит посторонний.
    # Функция отзыва в коде была с самого начала, но не вызывалась ниоткуда,
    # кроме тестов: экран честно писал «действующих ссылок N» и не давал их
    # закрыть. Отзыв не выкидывает уже вошедших — только перестаёт пускать новых.
    if invites:
        rows.append([("🔒 Отозвать ссылки-приглашения", "team_revoke")])
    # кнопки на каждого сотрудника (владельца не трогаем): передать права
    # владельца, разрешить/запретить #общий и убрать из команды — раздельными
    # рядами, чтобы тяжёлое по последствиям действие не оказалось соседней
    # кнопкой с лёгким (просьба 04.08 — #общий теперь per-человека, не общий
    # тумблер на всю команду: «кто-то может ошибиться, кто-то нет»).
    for m in members:
        if m.role != "owner":
            nm = (m.display_name or f"id {m.tg_id}")[:24]
            rows.append([(f"👑 Сделать владельцем: {nm}", f"team_owner:{m.tg_id}")])
            common_label = (("✅ " if m.can_use_common_tag else "") +
                            f"🌐 #общий: {nm}")
            rows.append([(common_label, f"team_common:{m.tg_id}")])
            rows.append([(f"➖ Убрать {nm}", f"team_rm:{m.tg_id}")])
    rows.append([("⬅️ Назад", "menu")])
    await target.answer("\n".join(lines), reply_markup=_kb(rows))


@router.callback_query(F.data == "team")
async def team_screen(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    if not is_owner:
        await cb.answer("Управление командой — только у владельца", show_alert=True)
        return
    await _render_team(cb.message, tenant_id, cb.bot)
    await cb.answer()


@router.callback_query(F.data == "team_revoke")
async def team_revoke(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    """Закрыть все действующие ссылки-приглашения конторы."""
    if not is_owner:
        await cb.answer("Только владелец", show_alert=True)
        return
    async with get_session() as s:
        invites = await repo.list_open_invites(s, tenant_id)
        n = 0
        for inv in invites:
            if await repo.revoke_team_invite(s, inv.token, tenant_id):
                n += 1
    await cb.answer(f"Отозвано ссылок: {n}" if n else "Действующих ссылок нет")
    await cb.message.answer(
        f"🔒 <b>Ссылки закрыты ({n}).</b>\n\n"
        "По старым ссылкам в кабинет больше никто не войдёт. Те, кто уже в "
        "команде, остаются — их убирают кнопкой «➖ Убрать».\n\n"
        "Нужно позвать нового сотрудника — нажмите «➕ Пригласить», "
        "выдам свежую ссылку.",
        reply_markup=_kb([[("👥 К команде", "team")], [("⬅️ В меню", "menu")]]))


@router.callback_query(F.data == "team_invite")
async def team_invite(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    if not is_owner:
        await cb.answer("Только владелец может приглашать", show_alert=True)
        return
    from app import config as _cfg
    async with get_session() as s:
        if await repo.team_seats_left(s, tenant_id) <= 0:
            await cb.answer(
                f"Мест нет: в конторе уже {_cfg.TEAM_LIMIT} человек. "
                f"Уберите неактивного сотрудника.", show_alert=True)
            return
        token = await repo.get_or_create_team_invite(s, tenant_id, cb.from_user.id)
    me = await cb.bot.get_me()
    link = f"https://t.me/{me.username}?start=team_{token}"
    await cb.message.answer(
        "🔗 <b>Постоянная ссылка-приглашение компании.</b>\n\n"
        "Перешлите её любому сотруднику. Он откроет — и получит доступ к этому "
        "кабинету (подключение аккаунтов, настройка рассылки), без отдельной "
        "оплаты.\n\n"
        f"<code>{link}</code>\n\n"
        "Ссылка одна на всю контору и НЕ одноразовая: по ней может зайти несколько "
        "разных людей (пока есть места), а сотрудник, вышедший из команды — "
        "вернуться этой же ссылкой снова.",
        reply_markup=_kb([[("⬅️ К команде", "team")]]))
    await cb.answer()


@router.callback_query(F.data == "team_leave")
async def team_leave(cb: CallbackQuery, is_owner: bool = True):
    if is_owner:
        await cb.answer("Владелец не может выйти из своей же команды", show_alert=True)
        return
    await cb.message.answer(
        "🚪 Выйти из команды? Доступ к кабинету пропадёт — рассылка с вашего "
        "аккаунта остановится. Вернуться можно той же пригласительной ссылкой.",
        reply_markup=_kb([[("✅ Да, выйти", "team_leave_confirm"),
                           ("❌ Отмена", "menu")]]))
    await cb.answer()


@router.callback_query(F.data == "team_leave_confirm")
async def team_leave_confirm(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    if is_owner:
        await cb.answer("Владелец не может выйти из своей же команды", show_alert=True)
        return
    async with get_session() as s:
        t = await repo.get_tenant(s, tenant_id)
        company = t.company_name if t else ""
        await repo.remove_member(s, tenant_id, cb.from_user.id)
    await cb.answer()
    await cb.message.answer(
        f"Вы вышли из команды компании <b>{_e(company) or '—'}</b>. Кабинет "
        "больше не отвечает на ваши сообщения.\n\n"
        "Чтобы вернуться — откройте ту же пригласительную ссылку, которую вам "
        "присылал владелец, ещё раз.")


@router.callback_query(F.data.startswith("team_common:"))
async def team_toggle_common(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    """Разрешить/запретить тег #общий ИМЕННО ЭТОМУ сотруднику (просьба 04.08)."""
    if not is_owner:
        await cb.answer("Только владелец может менять это право", show_alert=True)
        return
    try:
        mgr_id = int(cb.data.split(":", 1)[1])
    except ValueError:
        await cb.answer()
        return
    async with get_session() as s:
        members = await repo.list_members(s, tenant_id)
        row = next((m for m in members if m.tg_id == mgr_id), None)
        if row is None or row.role == "owner":
            await cb.answer("Сотрудник не найден", show_alert=True)
            return
        now = not row.can_use_common_tag
        await repo.set_member_common_permission(s, tenant_id, mgr_id, now)
    await cb.answer("#общий разрешён этому сотруднику" if now
                    else "#общий у этого сотрудника снова запрещён")
    await _render_team(cb.message, tenant_id, cb.bot)


@router.callback_query(F.data.startswith("team_rm:"))
async def team_remove(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    if not is_owner:
        await cb.answer("Только владелец может убирать сотрудников", show_alert=True)
        return
    try:
        rm_id = int(cb.data.split(":", 1)[1])
    except ValueError:
        await cb.answer()
        return
    async with get_session() as s:
        name = await repo.manager_name(s, tenant_id, rm_id)
        # Аккаунты ушедшего — ЕГО номера. Раньше удалялась только строка членства,
        # а его WhatsApp/Telegram/MAX продолжали рассылать заявки за контору:
        # человек ушёл, а его личный номер месяцами работал на бывшего работодателя.
        # Останавливаем каналы и снимаем аккаунты с активных.
        his = [a for a in await repo.list_accounts(s, tenant_id)
               if a.manager_tg_id == rm_id]
        ok = await repo.remove_member(s, tenant_id, rm_id)
        if ok:
            for a in his:
                await repo.set_account_status(s, a.id, AccountStatus.pending)
    stopped = 0
    if ok and his:
        from app.engine.manager import ENGINE
        for a in his:
            try:
                await ENGINE.stop_account(a.id)
                stopped += 1
            except Exception as e:
                log.warning("не удалось остановить аккаунт %s ушедшего: %s", a.id, e)
    await cb.answer("Сотрудник убран из команды" if ok
                    else "Не удалось убрать (владельца убрать нельзя)")
    if ok:
        # Уведомляем человека: молча отключить доступ — это выглядит как поломка
        # бота, и он идёт выяснять к владельцу. Одно сообщение снимает вопрос.
        try:
            await cb.bot.send_message(
                rm_id,
                "Вы больше не в команде этой компании — доступ к её кабинету закрыт.\n\n"
                + ("Ваши подключённые номера отключены от рассылки этой компании; "
                   "сами аккаунты остались вашими и ни к кому не перешли.\n\n"
                   if his else "")
                + "Если это недоразумение — свяжитесь с владельцем.")
        except Exception as e:
            log.info("не удалось уведомить ушедшего %s: %s", rm_id, e)
        if his:
            await cb.message.answer(
                f"➖ <b>{_e(name)}</b> убран из команды.\n"
                f"Его номеров отключено от рассылки: <b>{stopped} из {len(his)}</b>. "
                "Они больше не участвуют в рассылке компании.")
    await _render_team(cb.message, tenant_id, cb.bot)


@router.callback_query(F.data.startswith("team_owner:"))
async def team_owner_ask(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    """Передать права владельца — просьба 04.08 («плашка», кто теперь владелец).

    Действие необратимое одним тапом назад: текущий владелец теряет управление
    подпиской/командой/настройками рассылки СРАЗУ — поэтому отдельный явный шаг
    подтверждения с прямым текстом, что именно произойдёт (не тихий тумблер)."""
    if not is_owner:
        await cb.answer("Только владелец может передать права", show_alert=True)
        return
    try:
        new_owner_id = int(cb.data.split(":", 1)[1])
    except ValueError:
        await cb.answer()
        return
    async with get_session() as s:
        members = await repo.list_members(s, tenant_id)
    nm = next((m.display_name or f"id {m.tg_id}" for m in members if m.tg_id == new_owner_id), None)
    if nm is None:
        await cb.answer("Этого сотрудника уже нет в команде", show_alert=True)
        await _render_team(cb.message, tenant_id, cb.bot)
        return
    await cb.message.answer(
        f"👑 Сделать владельцем компании — <b>{_e(nm)}</b>?\n\n"
        "Вы СРАЗУ теряете права владельца: управление командой, настройки "
        "рассылки, подписку и оплату теперь ведёт он. Вы останетесь в команде "
        "обычным сотрудником — свои подключённые аккаунты не потеряете.\n\n"
        "Это можно отменить, только если новый владелец передаст права обратно.",
        reply_markup=_kb([[("✅ Да, передать права", f"team_owner_go:{new_owner_id}"),
                           ("❌ Отмена", "team")]]))
    await cb.answer()


@router.callback_query(F.data.startswith("team_owner_go:"))
async def team_owner_confirm(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    if not is_owner:
        await cb.answer("Только владелец может передать права", show_alert=True)
        return
    try:
        new_owner_id = int(cb.data.split(":", 1)[1])
    except ValueError:
        await cb.answer()
        return
    async with get_session() as s:
        ok = await repo.transfer_ownership(s, tenant_id, cb.from_user.id, new_owner_id)
    await cb.answer()
    if not ok:
        await cb.message.answer(
            "⚠️ Не удалось передать права (сотрудник уже покинул команду, или права "
            "уже переданы кем-то другим). Обновите экран «👥 Команда» и попробуйте снова.")
        return
    await cb.message.answer(
        "✅ Права владельца переданы. Теперь управление командой, настройками "
        "рассылки и подпиской — у нового владельца; у вас доступ обычного "
        "сотрудника.", reply_markup=_kb([[("⬅️ В меню", "menu")]]))
    try:
        await cb.bot.send_message(
            new_owner_id,
            "👑 Вам передали права владельца этого кабинета. Теперь вам доступны "
            "«👥 Команда», «⚙️ Настройки рассылки» и «📈 Статистика» — откройте "
            "меню кнопкой ниже.", reply_markup=_kb([[("📋 Меню", "menu")]]))
    except Exception:
        pass   # новый владелец узнает при следующем /start, если ЛС недоступны


# ---------------------------- статистика (дашборд) ---------------------------
_STATS_PERIODS = {"1": ("сегодня", 1), "7": ("неделя", 7), "30": ("месяц", 30)}


async def _render_stats(target, tenant_id: int, days: int, viewer_id: int = 0):
    async with get_session() as s:
        t = await repo.get_tenant(s, tenant_id)
        stats = await repo.manager_stats(s, tenant_id, days=days)
        # человекочитаемые имена
        names = {}
        for row in stats:
            names[row["manager_tg_id"]] = await repo.manager_name(s, tenant_id, row["manager_tg_id"])
    period = next((p[0] for p in _STATS_PERIODS.values() if p[1] == days), f"{days} дн")
    total_all = sum(r["total"] for r in stats)
    closed_all = sum(r["closed"] for r in stats)
    lines = [f"📈 <b>Статистика организации {_e(t.company_name) or ''}</b>",
             f"Период: <b>{period}</b>\n"]
    if not stats:
        lines.append("Заявок за этот период ещё не было.")
    else:
        lines.append(f"Всего заявок: <b>{total_all}</b> · закрыто: <b>{closed_all}</b> · "
                     f"открыто: <b>{total_all - closed_all}</b>\n")
        lines.append("<b>По менеджерам:</b>")
        for r in stats:
            nm = _e(names.get(r["manager_tg_id"], "—"))
            lines.append(
                f"• {nm}: заявок <b>{r['total']}</b> "
                f"(✅ {r['closed']} / ⏳ {r['open']}), средний охват {r['avg_reach']} групп")
    rows = [[(("✅ " if days == 1 else "") + "Сегодня", "stats:1"),
             (("✅ " if days == 7 else "") + "Неделя", "stats:7"),
             (("✅ " if days == 30 else "") + "Месяц", "stats:30")],
            [("📄 Выгрузить таблицей (CSV)", f"stats_csv:{days}")]]
    # «База контактов» — раздел владельца СЕРВИСА. Клиенту кнопку не показываем
    # вовсе: показать и не пустить хуже, чем не показывать (просьба 11.08).
    if _is_service_owner(viewer_id):
        rows.append([("👥 База контактов", "leads_base")])
    rows.append([("⬅️ Назад", "menu")])
    await target.answer("\n".join(lines), reply_markup=_kb(rows))


@router.callback_query(F.data == "stats")
async def stats_screen(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    if not is_owner:
        await cb.answer("Статистика — только у владельца", show_alert=True)
        return
    await _render_stats(cb.message, tenant_id, 7, viewer_id=cb.from_user.id)
    await cb.answer()


@router.callback_query(F.data.startswith("stats:"))
async def stats_period(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    if not is_owner:
        await cb.answer("Только владелец", show_alert=True)
        return
    days = int(cb.data.split(":", 1)[1])
    await _render_stats(cb.message, tenant_id, days, viewer_id=cb.from_user.id)
    await cb.answer()


@router.callback_query(F.data.startswith("stats_csv:"))
async def stats_csv(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    if not is_owner:
        await cb.answer("Только владелец", show_alert=True)
        return
    days = int(cb.data.split(":", 1)[1])
    async with get_session() as s:
        stats = await repo.manager_stats(s, tenant_id, days=days)
        rows_csv = ["менеджер;заявок;закрыто;открыто;средний_охват"]
        for r in stats:
            nm = (await repo.manager_name(s, tenant_id, r["manager_tg_id"])).replace(";", ",")
            rows_csv.append(f"{nm};{r['total']};{r['closed']};{r['open']};{r['avg_reach']}")
    import io
    from aiogram.types import BufferedInputFile
    data = ("﻿" + "\n".join(rows_csv)).encode("utf-8")  # BOM — Excel откроет с кириллицей
    await cb.message.answer_document(
        BufferedInputFile(data, f"statistika_{days}dn.csv"),
        caption=f"📄 Статистика за {days} дн — открывается в Excel/Google Sheets.")
    await cb.answer()


@router.callback_query(F.data == "leads_base")
async def leads_base(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    """База контактов, собранных из рабочих чатов всех подключённых аккаунтов."""
    if not _is_service_owner(cb.from_user.id, is_owner):
        await _deny_leads(cb, alert=True)
        return
    async with get_session() as s:
        leads = await repo.list_max_leads(s, tenant_id)
        by_pf = await repo.count_leads_by_platform(s, tenant_id)
    if not leads:
        await cb.message.answer(
            "👥 <b>База контактов пуста.</b>\n\n"
            "Бот собирает её сам раз в сутки: смотрит, кто пишет в ваших рабочих "
            "чатах, и складывает сюда — по всем подключённым аккаунтам и всем трём "
            "мессенджерам.\n\n"
            "Если аккаунты подключены только что — загляните завтра. По WhatsApp "
            "контакты копятся с момента подключения (история там недоступна), "
            "по MAX и Telegram подтягиваются и за прошлые дни.",
            reply_markup=_main_menu())
        await cb.answer()
        return
    titles = {"max": "MAX", "telegram": "Telegram", "whatsapp": "WhatsApp"}
    lines = " · ".join(f"{titles.get(k, k)} {v}" for k, v in sorted(by_pf.items()))
    contacted = sum(1 for l in leads if l.contacted_at is not None)
    with_phone = sum(1 for l in leads if l.phone)
    await cb.message.answer(
        f"👥 <b>База контактов: {len(leads)}</b>\n\n"
        f"По мессенджерам: {lines}\n"
        f"С телефоном: {with_phone}\n"
        f"Уже писали: {contacted} · ещё нет: {len(leads) - contacted}\n\n"
        "Собирается автоматически раз в сутки из ваших рабочих чатов.",
        reply_markup=_kb([[("📄 Выгрузить таблицей", "leads_csv")],
                          [("⬅️ Назад", "menu")]]))
    await cb.answer()


@router.callback_query(F.data == "leads_csv")
async def leads_csv(cb: CallbackQuery, tenant_id: int, is_owner: bool = True):
    if not is_owner:
        await cb.answer("Только владелец", show_alert=True)
        return
    await cb.answer("Готовлю таблицу…")
    async with get_session() as s:
        leads = await repo.list_max_leads(s, tenant_id)
    from aiogram.types import BufferedInputFile
    data = repo.leads_to_xlsx(leads)     # тот же формат, что в суточном дайджесте
    await cb.message.answer_document(
        BufferedInputFile(data, "kontakty.xlsx"),
        caption=(f"📄 Контактов: {len(leads)}. Открывается в Excel и Google Таблицах.\n\n"
                 "Собраны из ваших рабочих чатов — это люди, которые там пишут."))


# ============================ ЗАЯВКА ПРЯМО В БОТЕ ============================
# Главный сценарий продукта: менеджер пишет заявку СЮДА, в личку боту, и она
# уходит по ЕГО чатам с ЕГО аккаунтов. Никаких групп-источников.

_REQ_EXAMPLE = ("#заявка Экскаватор-погрузчик на завтра, Одинцово, 2 смены, "
                "оплата нал, 8-926-111-22-33")


def _fmt_channel_breakdown(ch: str, n: int, breakdown: dict) -> str:
    # «проф.» — совпала категория техники, «общ.» — группа без категории или
    # универсальная («Спецтехника Москва» — участвует как добор наравне с общими,
    # не бонус сверху). Просьба 04.08: видно, СКОЛЬКО ушло в какие именно группы —
    # а не просто общее число, за которым не разглядеть состав (как в инциденте
    # с 379 чатами).
    bd = breakdown.get(ch) or {}
    common_total = bd.get("common", 0) + bd.get("universal", 0)
    detail = ", ".join(
        f"{label} {v}" for label, v in
        ((("проф."), bd.get("profile", 0)), (("общ."), common_total)) if v)
    return f"{ch} {n} ({detail})" if detail else f"{ch} {n}"


async def _show_accepted(msg: Message, res: dict):
    """Отчёт «заявка пошла в рассылку» + кнопка отмены (общий хвост для прямого
    пути и confirm_plan). res — результат handle_request(confirm=False)/confirm_plan."""
    counts = res.get("counts") or {}
    breakdown = res.get("breakdown") or {}
    parts = " · ".join(_fmt_channel_breakdown(ch, n, breakdown)
                       for ch, n in counts.items() if n) or "—"
    await msg.answer(
        f"✅ <b>Заявка принята и пошла в рассылку</b>\n"
        f"Чатов: <b>{res.get('planned', 0)}</b>  ({_e(parts)})\n\n"
        f"Когда всё разойдётся, пришлю отчёт о доставке.",
        reply_markup=_main_menu())
    dispatch_id = res.get("dispatch_id")
    if dispatch_id:
        # Отдельным сообщением: пока рассылка идёт (батчами с паузами анти-бана),
        # можно остановить оставшиеся пачки. Просьба 04.08: кнопка теперь ЕЩЁ И
        # пытается удалить «для всех» уже отправленное — предупреждаем в тексте,
        # что это попытка, а не гарантия (WhatsApp/Telegram могут отклонить отзыв,
        # если истекло их собственное окно на удаление).
        await msg.answer(
            "Рассылка идёт пачками с паузами — можно остановить и попробовать "
            "удалить уже отправленное (получится не всегда — зависит от мессенджера):",
            reply_markup=_kb([[("🛑 Отменить и удалить отправленное", f"cancel_bcast:{dispatch_id}")]]))


async def _run_request(msg: Message, tenant_id: int, text: str):
    """Показать предпросмотр заявки (профильных/общих групп) и ждать подтверждения
    кнопкой — просьба 04.08: не рассылать вслепую, дать увидеть охват ДО отправки."""
    from app.engine.manager import ENGINE
    uid = msg.from_user.id
    wait = await msg.answer("⏳ Подбираю чаты…")

    async def _notify(t: str):
        await msg.answer(_e(t))

    res = await ENGINE.handle_request(
        tenant_id,
        chat_id=f"bot:{uid}",          # «чат» заявки = личка этого менеджера
        message_id=str(msg.message_id),
        text=text,
        manager_tg_id=uid,             # автор известен точно — рассылаем от его лица
        notify=_notify,
        confirm=True,                 # просьба 04.08: сначала предпросмотр, не рассылка
    )
    try:
        await wait.delete()
    except Exception:
        pass
    if res and res.get("awaiting_confirm") and res.get("plan_id"):
        breakdown = res.get("breakdown") or {}
        kind = res.get("kind") or "Заявка"
        names = ", ".join(res.get("matched_names") or []) or "без категории"
        planned = res.get("planned", 0)
        # Просьба 04.08: разные типы заявки НЕ смешиваем в одном «профильных/общих» —
        # #машинист/#свободно/#чс идут в СВОЙ изолированный пул целиком (это не
        # «профиль» и не «общие» в привычном смысле), и это должно быть видно ДО
        # отправки, а не только по факту («опять» — инцидент с двойным тегом, когда
        # заявка на машиниста без этой подписи выглядела как обычная и пугала).
        if kind == "Машинист":
            head = (f"👷 <b>Заявка на МАШИНИСТА (человека, не технику)</b>\n"
                    f"Уйдёт ТОЛЬКО в чаты экипажа: <b>{planned}</b>")
        elif kind == "Свободная техника":
            head = (f"🆓 <b>Свободная техника</b>\n"
                    f"Уйдёт ТОЛЬКО в чаты «свободная техника»: <b>{planned}</b>")
        elif kind == "ЧС":
            head = (f"⚠️ <b>ЧС / жалоба на контрагента</b>\n"
                    f"Уйдёт ТОЛЬКО в чаты чёрного списка: <b>{planned}</b>")
        else:
            # Просьба 04.08: РОВНО 2 числа — профильных и общих (спецтех/
            # универсальные считаем в «общих», как они и работают по факту —
            # добор наравне, без отдельного бонуса, см. инцидент с universal-лимитом).
            profile_total = sum(bd.get("profile", 0) for bd in breakdown.values())
            common_total = sum(bd.get("common", 0) + bd.get("universal", 0)
                               for bd in breakdown.values())
            head = (f"📋 <b>Готово к рассылке — {_e(names)}</b>\n"
                    f"Всего чатов: <b>{planned}</b>\n"
                    f"  • профильных (категория «{_e(names)}»): <b>{profile_total}</b>\n"
                    f"  • общих (включая спецтех-добор): <b>{common_total}</b>")
        # #общий (просьба 04.08): явно сказать, сработал ли тег — иначе человек не
        # поймёт, почему заявка ушла шире/уже, чем обычно у него.
        if res.get("common"):
            if res.get("common_applied"):
                head += ("\n\n🌐 <b>#общий сработал</b> — уйдёт по всем подключённым "
                         "аккаунтам команды, не только вашим.")
            else:
                head += ("\n\n⚠️ <b>#общий проигнорирован</b> — этот тег доступен только "
                         "владельцу (или сотрудникам, если он разрешил это в настройках "
                         "рассылки). Заявка уйдёт как обычная, по вашим чатам.")
        # ⚠️ ПОХОЖЕ, ИЩУТ ЧЕЛОВЕКА, А ТЕГ #машинист ЗАБЫТ.
        # Инцидент 10.08: «Машиниста в тралах вы искали» ушло как обычная заявка
        # в чаты тралов — там ищут технику, и клиента из группы выгнали
        # («в следующий раз удаление за подобные сообщения»). Тег #машинист для
        # этого и есть: он уходит строго в чаты людей. Предупреждаем ДО отправки —
        # вылет из рабочей группы стоит дороже одного лишнего вопроса.
        from app.engine import routing as _rt
        if res.get("kind") == "Заявка" and _rt.looks_like_hiring(text):
            head += ("\n\n👷 <b>Похоже, вы ищете человека, а не технику.</b>\n"
                     "Сейчас заявка уйдёт в чаты ТЕХНИКИ — там за такое удаляют "
                     "из группы. Для поиска людей поставьте в начале "
                     "<code>#машинист</code>, и уйдёт только в чаты, где сидят "
                     "машинисты и водители.")
        await msg.answer(
            f"{head}\n\nРазослать?",
            reply_markup=_kb([[("✅ Разослать", f"plan_go:{res['plan_id']}"),
                              ("❌ Отмена", f"plan_no:{res['plan_id']}")]]))
        return
    if res and res.get("ok"):
        # ok=True без awaiting_confirm не бывает при confirm=True (см. handle_request),
        # но на всякий случай не молчим — отвечаем как есть.
        await _show_accepted(msg, res)


@router.callback_query(F.data.startswith("cancel_bcast:"))
async def cancel_broadcast(cb: CallbackQuery, tenant_id: int):
    """Остановить ещё не завершённые пачки рассылки и попытаться удалить уже
    отправленное (кнопка на «Заявка принята», просьба 04.08)."""
    from app.engine.manager import ENGINE
    dispatch_id = cb.data.split(":", 1)[1]
    ok = ENGINE.cancel_dispatch(dispatch_id, tenant_id=tenant_id)
    # Кнопка убирается в любом случае — повторный тап по ней бессмыслен: либо уже
    # остановили, либо рассылка успела завершиться сама, пока палец летел к экрану.
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if ok:
        await cb.answer("Останавливаю и пробую удалить отправленное — отчёт придёт следующим сообщением.")
    else:
        await cb.answer("Рассылка уже завершена — отменять нечего.", show_alert=True)


@router.callback_query(F.data.startswith("plan_go:"))
async def plan_confirm(cb: CallbackQuery, tenant_id: int):
    """«✅ Разослать» на предпросмотре (просьба 04.08) — план реально запускается."""
    from app.engine.manager import ENGINE
    plan_id = cb.data.split(":", 1)[1]
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    res = await ENGINE.confirm_plan(plan_id, tenant_id=tenant_id)
    if res and res.get("already"):
        # Второй тап по той же кнопке (или тап со старого экрана). Раньше это
        # давало «Предпросмотр устарел, пришлите заявку заново» — человек верил
        # и отправлял ДУБЛЬ партнёрам, хотя рассылка уже шла.
        await cb.answer("Эта заявка уже рассылается — повторно отправлять не нужно.",
                        show_alert=True)
        return
    if not res:
        await cb.answer("Предпросмотр устарел (прошло больше 10 минут) — пришлите заявку заново.",
                        show_alert=True)
        return
    await cb.answer("Разослал.")
    await _show_accepted(cb.message, res)


@router.callback_query(F.data.startswith("plan_no:"))
async def plan_discard(cb: CallbackQuery, tenant_id: int):
    """«❌ Отмена» на предпросмотре — рассылки не было вообще, просто выбрасываем план."""
    from app.engine.manager import ENGINE
    plan_id = cb.data.split(":", 1)[1]
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    ENGINE.discard_plan(plan_id, tenant_id=tenant_id)
    await cb.answer("Отменено, никуда не разослано.")


@router.callback_query(F.data == "newreq")
async def newreq_start(cb: CallbackQuery, state: FSMContext, tenant_id: int):
    """Мастер отправки заявки — для тех, кто не помнит формат тега."""
    async with get_session() as s:
        accounts = await repo.list_accounts(s, tenant_id)
    mine = [a for a in accounts
            if a.manager_tg_id == cb.from_user.id and a.status == AccountStatus.active]
    if not mine:
        await cb.message.answer(
            "📱 Сначала подключите свой мессенджер — рассылать пока не с чего.\n\n"
            "Нажмите «📱 Подключить аккаунт»: WhatsApp, MAX или Telegram. "
            "Заявки будут уходить с ВАШЕГО аккаунта по ВАШИМ чатам.",
            reply_markup=_main_menu())
        await cb.answer()
        return
    await state.set_state(ReqFSM.text)
    plats = ", ".join(sorted({PLATFORM_TITLES[a.platform] for a in mine}))
    await cb.message.answer(
        "📢 <b>Новая заявка</b>\n\n"
        "Напишите текст заявки одним сообщением — что нужно, когда, где, телефон.\n"
        f"<i>Пример:</i>\n<code>{_e(_REQ_EXAMPLE)}</code>\n\n"
        f"Уйдёт с ваших аккаунтов: <b>{_e(plats)}</b>.\n"
        "Тег можно не писать — я сам пойму.",
        reply_markup=_kb([[("⬅️ Отмена", "menu")]]))
    await cb.answer()


@router.message(ReqFSM.text, F.text)
async def newreq_got_text(msg: Message, state: FSMContext, tenant_id: int):
    await state.clear()
    text = (msg.text or "").strip()
    if len(text) < 10:
        await msg.answer(
            "Слишком коротко — партнёры из такого текста ничего не поймут.\n"
            f"Напишите подробнее, например:\n<code>{_e(_REQ_EXAMPLE)}</code>",
            reply_markup=_main_menu())
        return
    # В мастере тег необязателен — дописываем сами, чтобы движок узнал заявку.
    # ВАЖНО: проверяем ВСЕ 4 тега (classify_all), а не только заявка/свободно —
    # иначе текст, начинающийся с #машинист или #чс, получал ВТОРОЙ тег «#заявка»
    # поверх своего, и route() видел ОБА тега сразу → «kind=Заявка» вместо
    # «Машинист»/«ЧС», и заявка на человека улетала в 49 обычных технических
    # чатов вместо 8 чатов экипажа (боевой инцидент 04.08, повторился дважды).
    if not any(routing.classify_all(text).values()):
        text = f"#заявка {text}"
    await _run_request(msg, tenant_id, text)


@router.message(ReqFSM.text, F.photo | F.document | F.video)
async def newreq_got_media(msg: Message, state: FSMContext, tenant_id: int):
    """Заявка ФОТОГРАФИЕЙ с подписью — обычный способ в поле.

    Прораб фоткает объект и пишет текст в подписи к снимку. Раньше мастер ждал
    строго `F.text`, и такое сообщение не ловил НИКТО: бот молчал, человек считал
    его сломанным, а заявка не уходила. Рассылаем текст подписи (сам файл в чужие
    чаты не шлём — это отдельный канал доверия и отдельный риск).
    """
    caption = (msg.caption or "").strip()
    if len(caption) < 10:
        await msg.answer(
            "Вижу файл, но заявку рассылаю <b>текстом</b> — партнёрам нужны "
            "детали: что за техника, куда, когда, телефон.\n\n"
            "Напишите заявку <b>в подписи к фото</b> или обычным сообщением, "
            f"например:\n<code>{_e(_REQ_EXAMPLE)}</code>",
            reply_markup=_main_menu())
        return
    await state.clear()
    text = caption
    if not any(routing.classify_all(text).values()):
        text = f"#заявка {text}"
    await msg.answer("📎 Взял текст из подписи к файлу — сам файл в чаты не отправляю.")
    await _run_request(msg, tenant_id, text)


@router.message(F.photo | F.document | F.video)
async def any_media_request(msg: Message, state: FSMContext, tenant_id: int):
    """Фото/файл вне мастера. Если в подписи есть тег — это заявка, обрабатываем
    как обычный быстрый путь. Если нет — подсказываем, а не молчим."""
    if await state.get_state() is not None:
        return                      # идёт другой диалог — не мешаем
    caption = (msg.caption or "").strip()
    if caption and any(routing.classify_all(caption).values()):
        await msg.answer("📎 Взял текст из подписи к файлу — сам файл в чаты не отправляю.")
        await _run_request(msg, tenant_id, caption)
        return
    await msg.answer(
        "Файл получил, но рассылаю я <b>текст</b> заявки.\n\n"
        "Нажмите «📢 Разослать заявку» и напишите её — или пришлите фото "
        "с заявкой <b>в подписи</b>.",
        reply_markup=_main_menu())


@router.message(F.text)
async def any_text_request(msg: Message, state: FSMContext, tenant_id: int):
    """Свободный текст в личке бота.

    С тегом «#заявка» / «#свободнаятехника» / «#машинист» / «#чс» — сразу в
    рассылку (быстрый путь для тех, кто привык к тегам). Без тега — подсказываем,
    как отправить, а не молчим: молчащий бот выглядит сломанным."""
    if await state.get_state() is not None:
        return  # идёт другой диалог (ввод кода и т.п.) — не мешаем
    text = (msg.text or "").strip()
    if not text or text.startswith("/"):
        return
    # ВСЕ 4 тега (classify_all), не только заявка/свободно — иначе «#машинист …»
    # и «#чс …», отправленные ПРЯМО с тегом, отклонялись бы как «нет тега» вместо
    # рассылки (тот же класс бага, что был в мастере — просьба 04.08).
    if any(routing.classify_all(text).values()):
        await _run_request(msg, tenant_id, text)
        return
    await msg.answer(
        "Чтобы разослать заявку, нажмите <b>«📢 Разослать заявку»</b> — "
        "я задам вопросы сам.\n\n"
        f"Либо напишите сообщение с тегом:\n<code>{_e(_REQ_EXAMPLE)}</code>",
        reply_markup=_main_menu())


# --------------------- фабрика роутера на каждого тенанта ---------------------
def build_client_router() -> Router:
    """Свежий Router с теми же обработчиками, что и модульный `router`.

    ЗАЧЕМ: aiogram запрещает подключать ОДИН Router к нескольким Dispatcher
    ('Router is already attached'). Раньше все кабинет-боты делили общий
    `router`, поэтому поднимался только ПЕРВЫЙ тенант, а каждый следующий
    кабинет-бот падал при старте и молча не отвечал. Теперь на каждого тенанта
    собираем отдельный роутер, переиспользуя уже зарегистрированные обработчики
    и middleware (они не зависят от родительского роутера — держат только
    колбэк и фильтры).
    """
    r = Router(name="client-tenant")
    for name, tmpl in router.observers.items():
        dst = r.observers[name]
        dst.handlers.extend(tmpl.handlers)
        dst.outer_middleware._middlewares.extend(tmpl.outer_middleware._middlewares)
        dst.middleware._middlewares.extend(tmpl.middleware._middlewares)
    return r
