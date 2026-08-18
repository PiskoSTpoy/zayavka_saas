# -*- coding: utf-8 -*-
"""
Операции над данными (тонкий слой над ORM). Боты и движок зовут ТОЛЬКО эти
функции, а не лезут в модели напрямую — так проще менять хранилище и логику.

Секреты принимаются/отдаются в ОТКРЫТОМ виде на границе этого слоя, а в БД
кладутся зашифрованными (app.crypto). Наружу расшифровка — только явными
*_secret() геттерами, чтобы случайно не залогировать пароль.
"""
from __future__ import annotations

import datetime as dt
import json
from typing import Optional

from sqlalchemy import select, delete, func, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app import config, crypto
from app.models import (
    Account,
    AccountStatus,
    AppSetting,
    Category,
    DelayedRequest,
    RequestReply,
    SentMessage,
    DestGroup,
    GroupActivity,
    MarketplaceSubscriber,
    MarketplaceSubscription,
    MaxLead,
    Payment,
    PendingReferral,
    Platform,
    ReferralEarning,
    ReportChat,
    RequestStat,
    SourceChat,
    Subscription,
    SubStatus,
    TeamInvite,
    Tenant,
    TenantMember,
    TenantStatus,
)


class TeamFull(Exception):
    """В команде уже максимум людей по тарифу (config.TEAM_LIMIT)."""


class PhoneBusy(Exception):
    """Этот номер уже подключён в ДРУГОЙ конторе.

    Почему это запрещено: WhatsApp/MAX держат «привязанное устройство» на номер.
    Если один номер подключить в двух конторах, поднимутся ДВА сокета — они начнут
    выбивать друг друга (connectionReplaced 440 → loggedOut 401), и в итоге не
    работает НИ ОДИН. Именно так в боевом логе набралось 134 разлогина."""


async def phone_owner_tenant(s: AsyncSession, platform: Platform, phone: str,
                             exclude_tenant_id: int) -> Optional[int]:
    """Есть ли этот номер в ДРУГОЙ конторе (любой статус, кроме удалённых)? → tenant_id."""
    phone = (phone or "").strip()
    if not phone:
        return None
    # Считаем «занятым» только номер, который РЕАЛЬНО живёт в другой конторе или
    # находится в процессе входа. Брошенный (pending) или сломанный (banned/error)
    # не должен запирать номер навсегда — иначе человек не сможет перенести его к себе.
    busy = (AccountStatus.active, AccountStatus.awaiting_code, AccountStatus.awaiting_2fa)
    res = await s.execute(
        select(Account.tenant_id).where(
            Account.platform == platform,
            Account.phone == phone,
            Account.tenant_id != exclude_tenant_id,
            Account.status.in_(busy),
        ).limit(1))
    row = res.scalar_one_or_none()
    return int(row) if row is not None else None


async def phone_owner_account(s: AsyncSession, platform: Platform, phone: str,
                              exclude_tenant_id: int) -> Optional[Account]:
    """Как phone_owner_tenant, но отдаёт сам аккаунт (просьба 06.08: самообслуживаемый
    перенос номера между СВОИМИ конторами — владельцу не нужно идти в другой кабинет
    руками, если он и там владелец/участник команды)."""
    phone = (phone or "").strip()
    if not phone:
        return None
    busy = (AccountStatus.active, AccountStatus.awaiting_code, AccountStatus.awaiting_2fa)
    res = await s.execute(
        select(Account).where(
            Account.platform == platform,
            Account.phone == phone,
            Account.tenant_id != exclude_tenant_id,
            Account.status.in_(busy),
        ).limit(1))
    return res.scalar_one_or_none()


async def can_manage_tenant(s: AsyncSession, tenant_id: int, tg_id: int) -> bool:
    """Владелец ИЛИ участник команды этой конторы — тот, кому можно доверить
    самообслуживаемые действия внутри неё (напр. отвязать номер, чтобы перенести
    в другую свою контору)."""
    t = await s.get(Tenant, tenant_id)
    if t is not None and int(t.owner_tg_id) == int(tg_id):
        return True
    return await is_team_member(s, tenant_id, tg_id)


def _as_aware(d: Optional[dt.datetime]) -> Optional[dt.datetime]:
    """SQLite не хранит таймзону → читается наивная дата. Считаем такие как UTC,
    чтобы сравнение с now(UTC) не падало. Для Postgres (aware) — no-op."""
    if d is not None and d.tzinfo is None:
        return d.replace(tzinfo=dt.timezone.utc)
    return d


# ------------------------------- tenants -------------------------------------
async def get_tenant_by_owner(s: AsyncSession, owner_tg_id: int) -> Optional[Tenant]:
    """Контора владельца. Если из-за гонки при регистрации их оказалось несколько —
    берём ту, у которой уже есть бот (иначе самую раннюю), а не падаем с
    MultipleResultsFound: раньше такая гонка ломала /start НАВСЕГДА."""
    res = await s.execute(
        select(Tenant).where(Tenant.owner_tg_id == owner_tg_id).order_by(Tenant.id)
    )
    rows = list(res.scalars().all())
    if not rows:
        return None
    if len(rows) > 1:
        with_bot = [t for t in rows if t.client_bot_token_enc]
        return with_bot[0] if with_bot else rows[0]
    return rows[0]


async def get_tenant(s: AsyncSession, tenant_id: int) -> Optional[Tenant]:
    return await s.get(Tenant, tenant_id)


async def list_tenants_by_owner(s: AsyncSession, owner_tg_id: int) -> list[Tenant]:
    """ВСЕ конторы владельца. Один пользователь может держать несколько кабинетов-
    ботов рассылки (каждый — свой tenant со своим ботом и своими аккаунтами)."""
    res = await s.execute(
        select(Tenant).where(Tenant.owner_tg_id == owner_tg_id).order_by(Tenant.id)
    )
    return list(res.scalars().all())


# ------------------- контора ПО ПОЛЬЗОВАТЕЛЮ (единый бот) --------------------
# Кабинет-бот на контору отвечает на вопрос «чей это бот» токеном, и tenant_id
# кладётся в Dispatcher один раз при старте (runner.py). В ЕДИНОМ боте
# Dispatcher один на всех, поэтому контору приходится определять на КАЖДЫЙ
# апдейт — по пользователю. Ниже кирпичи для этого.
#
# Готового резолвера в проекте не было: list_tenants_by_owner видит только
# владение, find_tenant_for_user — только членство и возвращает ОДНУ контору.
async def list_tenants_of_user(s: AsyncSession, tg_id: int) -> list[Tenant]:
    """ВСЕ конторы пользователя: где он владелец ∪ где он в команде.

    Без дублей и в стабильном порядке (по id): владелец конторы почти всегда
    ещё и её TenantMember (ensure_owner_member), поэтому объединение обязано
    схлопывать повторы, иначе человек увидит свою контору в списке дважды.
    """
    tg_id = int(tg_id)
    res = await s.execute(
        select(Tenant)
        .outerjoin(TenantMember, TenantMember.tenant_id == Tenant.id)
        .where(or_(Tenant.owner_tg_id == tg_id, TenantMember.tg_id == tg_id))
        .order_by(Tenant.id)
    )
    out: list[Tenant] = []
    seen: set[int] = set()
    for t in res.scalars().all():
        if t.id not in seen:
            seen.add(t.id)
            out.append(t)
    return out


def _cur_tenant_key(tg_id: int) -> str:
    return f"cur_tenant:{int(tg_id)}"


async def get_current_tenant_id(s: AsyncSession, tg_id: int) -> Optional[int]:
    """Контора, выбранная пользователем ранее. None — выбора нет или он протух.

    ВСЕГДА перепроверяем права: человека могли исключить из команды или контору
    удалить, а ключ остался бы жить вечно. Протухший ключ стираем сразу — иначе
    исключённый сотрудник сохранил бы доступ к чужому кабинету до тех пор, пока
    сам не переключится.
    """
    raw = await get_setting(s, _cur_tenant_key(tg_id), "")
    if not raw.isdigit():
        return None
    tid = int(raw)
    if await can_manage_tenant(s, tid, tg_id):
        return tid
    await set_setting(s, _cur_tenant_key(tg_id), "")
    return None


async def set_current_tenant(s: AsyncSession, tg_id: int, tenant_id: int) -> bool:
    """Запомнить активную контору. False — нет прав, ключ НЕ записан.

    Проверка прав внутри, а не у вызывающего: переключение приходит кнопкой,
    то есть tenant_id управляется клиентом. Без проверки подставленный
    callback_data открывал бы чужой кабинет целиком.
    """
    if not await can_manage_tenant(s, tenant_id, tg_id):
        return False
    await set_setting(s, _cur_tenant_key(tg_id), str(int(tenant_id)))
    return True


async def resolve_user_tenant(s: AsyncSession, tg_id: int
                              ) -> tuple[Optional[int], list[Tenant]]:
    """(активная контора | None, все конторы пользователя).

    Правило: сохранённый выбор → иначе единственная контора → иначе None
    (у человека их несколько и он ещё не выбирал — вызывающий покажет выбор).
    Ноль контор — тоже None: это не «доступ закрыт», а «пора подключаться».
    """
    tenants = await list_tenants_of_user(s, tg_id)
    if not tenants:
        return None, []
    cur = await get_current_tenant_id(s, tg_id)
    if cur is not None and any(t.id == cur for t in tenants):
        return cur, tenants
    if len(tenants) == 1:
        return tenants[0].id, tenants
    return None, tenants


async def all_active_tenants(s: AsyncSession) -> list[Tenant]:
    """Конторы, которые движок обязан обслуживать.

    Отличие от all_tenants_with_bot: та считает живой контору по НАЛИЧИЮ ТОКЕНА
    кабинет-бота. В едином боте своего бота нет ни у кого, и по той выборке все
    конторы разом стали бы невидимыми для фоновых задач — не поднялись бы
    воркеры, не пришли сводки, не собрались контакты.

    Признак здесь честнее: контора активна ИЛИ у неё есть хоть один
    подключённый аккаунт-рассыльщик. Легаси-конторы проходят по обоим
    признакам, поэтому для них ничего не меняется.
    """
    res = await s.execute(
        select(Tenant)
        .outerjoin(Account, Account.tenant_id == Tenant.id)
        .where(or_(Tenant.status == TenantStatus.active,
                   Tenant.client_bot_token_enc != "",
                   Account.id.is_not(None)))
        .order_by(Tenant.id)
    )
    out: list[Tenant] = []
    seen: set[int] = set()
    for t in res.scalars().all():
        if t.id not in seen:
            seen.add(t.id)
            out.append(t)
    return out


async def latest_botless_tenant(s: AsyncSession, owner_tg_id: int) -> Optional[Tenant]:
    """Самая свежая контора владельца, у которой ещё НЕТ клиентского бота — к ней
    привязываем присланный вручную токен (когда автосоздание не сработало)."""
    res = await s.execute(
        select(Tenant).where(
            Tenant.owner_tg_id == owner_tg_id,
            Tenant.client_bot_token_enc == "",
        ).order_by(Tenant.id.desc())
    )
    return res.scalars().first()


async def create_tenant(s: AsyncSession, owner_tg_id: int, company_name: str = "") -> Tenant:
    t = Tenant(owner_tg_id=owner_tg_id, company_name=company_name, status=TenantStatus.created)
    s.add(t)
    await s.flush()
    # пустая подписка в статусе pending
    s.add(Subscription(tenant_id=t.id, status=SubStatus.pending))
    await s.flush()
    return t


async def set_company_name(s: AsyncSession, tenant_id: int, name: str) -> None:
    t = await s.get(Tenant, tenant_id)
    if t:
        t.company_name = name.strip()[:200]


async def set_client_bot(s: AsyncSession, tenant_id: int, token: str, username: str,
                         source: str = "") -> None:
    """Сохранить токен и @username созданного клиентского бота (токен шифруется).

    source: 'botfather' — бот создан нами (тратит один из 20 слотов Telegram-
    аккаунта владельца), 'manual' — клиент принёс токен своего бота (лимит не
    трогает). Владелец сервиса следит за остатком слотов в админ-панели."""
    t = await s.get(Tenant, tenant_id)
    if t:
        first_time = not t.client_bot_token_enc
        t.client_bot_token_enc = crypto.box().encrypt(token)
        t.client_bot_username = username.lstrip("@")[:64]
        t.status = TenantStatus.active
        if source:
            t.bot_source = source[:16]
        # Дату ставим только при ПЕРВОЙ регистрации: замена токена у живого
        # кабинета не должна выглядеть как «сегодня создан ещё один бот».
        if first_time and not t.bot_created_at:
            t.bot_created_at = dt.datetime.now(dt.timezone.utc)


BOTFATHER_LIMIT = 20        # столько ботов Telegram разрешает одному аккаунту


async def admin_bot_stats(s: AsyncSession) -> dict:
    """Сводка по ботам кабинетов для админ-панели.

    Отдельно считаем созданные нами (едят лимит 20) и принесённые клиентами.
    За «сегодня» берём bot_created_at; у ботов, заведённых до появления поля,
    его нет — они попадают только в общие счётчики, и это честно: задним числом
    дату регистрации взять неоткуда."""
    res = await s.execute(select(Tenant))
    rows = [t for t in res.scalars().all() if t.client_bot_username]
    now = dt.datetime.now(dt.timezone.utc)
    day_ago = now - dt.timedelta(days=1)
    today = [t for t in rows if _as_aware(t.bot_created_at) and _as_aware(t.bot_created_at) >= day_ago]
    ours = [t for t in rows if t.bot_source == "botfather"]
    return {
        "total": len(rows),
        "ours": len(ours),
        "theirs": len([t for t in rows if t.bot_source == "manual"]),
        "unknown": len([t for t in rows if not t.bot_source]),
        "today": len(today),
        "today_ours": len([t for t in today if t.bot_source == "botfather"]),
        "limit": BOTFATHER_LIMIT,
        "left": max(0, BOTFATHER_LIMIT - len(ours)),
    }


async def admin_request_stats(s: AsyncSession, days: int = 1) -> dict:
    """Сколько заявок разослано по ВСЕМ конторам за период — для админ-панели."""
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    res = await s.execute(select(RequestStat))
    rows = [r for r in res.scalars().all() if _as_aware(r.created_at) and _as_aware(r.created_at) >= since]
    by_tenant: dict[int, dict] = {}
    for r in rows:
        d = by_tenant.setdefault(r.tenant_id, {"requests": 0, "delivered": 0})
        d["requests"] += 1
        d["delivered"] += int(r.groups_delivered or 0)
    return {
        "requests": len(rows),
        "delivered": sum(int(r.groups_delivered or 0) for r in rows),
        "planned": sum(int(r.groups_planned or 0) for r in rows),
        "tenants": by_tenant,
    }


async def get_client_bot_token(s: AsyncSession, tenant_id: int) -> str:
    t = await s.get(Tenant, tenant_id)
    if not t or not t.client_bot_token_enc:
        return ""
    return crypto.box().decrypt(t.client_bot_token_enc)


async def all_tenants_with_bot(s: AsyncSession) -> list[Tenant]:
    """Тенанты, у которых уже есть клиентский бот — их надо поднять в runner."""
    res = await s.execute(select(Tenant).where(Tenant.client_bot_token_enc != ""))
    return list(res.scalars().all())


async def set_tenant_status(s: AsyncSession, tenant_id: int, status: TenantStatus) -> None:
    t = await s.get(Tenant, tenant_id)
    if t:
        t.status = status


async def get_send_pacing(s: AsyncSession, tenant_id: int) -> tuple[int, int]:
    """(batch_size, pause_sec) — пауза после каждых batch_size групп, в СЕКУНДАХ.
    batch_size=0 → пауз нет.

    Пауза считалась в минутах, а клиент попросил 30 секунд (он и вручную шлёт пачку
    раз в ~15с). Тем, кто настроил паузу до перехода, поднимаем старое значение:
    пустые секунды при заполненных минутах — это «настроено раньше», а не «без пауз».
    Как только человек тронет настройку в кабинете, оба поля станут согласованы.
    """
    t = await s.get(Tenant, tenant_id)
    if not t:
        return 0, 0
    sec = int(t.send_batch_pause_sec or 0)
    if sec == 0:
        sec = int(t.send_batch_pause_min or 0) * 60
    return int(t.send_batch_size or 0), sec


async def set_send_pacing(s: AsyncSession, tenant_id: int, batch_size: int, pause_sec: int) -> None:
    """pause_sec — пауза между пачками в секундах (0 = без пауз)."""
    t = await s.get(Tenant, tenant_id)
    if t:
        t.send_batch_size = max(0, int(batch_size))
        sec = max(0, int(pause_sec))
        t.send_batch_pause_sec = sec
        # Старое поле держим согласованным: иначе оно «воскресит» прежнюю паузу в
        # get_send_pacing, когда человек выставит 0 секунд («без пауз»).
        t.send_batch_pause_min = sec // 60


async def get_send_target(s: AsyncSession, tenant_id: int) -> int:
    """Сколько групп на одну заявку на аккаунт (0 = все подходящие)."""
    t = await s.get(Tenant, tenant_id)
    return int(t.send_per_request) if t and t.send_per_request is not None else 20


async def set_send_target(s: AsyncSession, tenant_id: int, per_request: int) -> None:
    t = await s.get(Tenant, tenant_id)
    if t:
        t.send_per_request = max(0, int(per_request))


async def get_send_target_scope(s: AsyncSession, tenant_id: int) -> str:
    """Как считать лимит «групп на заявку» при нескольких номерах:
    "per_account" — на каждый номер (прежнее поведение), "total" — всего на
    заявку, поровну между номерами. См. models.py::send_target_scope."""
    t = await s.get(Tenant, tenant_id)
    scope = (getattr(t, "send_target_scope", "") or "") if t else ""
    return "total" if scope == "total" else "per_account"


async def set_send_target_scope(s: AsyncSession, tenant_id: int, scope: str) -> None:
    t = await s.get(Tenant, tenant_id)
    if t:
        t.send_target_scope = "total" if scope == "total" else "per_account"


async def get_smart_routing(s: AsyncSession, tenant_id: int) -> bool:
    """True — «умный» подбор по категориям; False (по умолчанию) — РАНДОМНАЯ рассылка
    в любые N групп без привязки к типу техники (как просит заказчик)."""
    t = await s.get(Tenant, tenant_id)
    return bool(t.smart_routing) if t and t.smart_routing is not None else False


async def set_smart_routing(s: AsyncSession, tenant_id: int, enabled: bool) -> None:
    t = await s.get(Tenant, tenant_id)
    if t:
        t.smart_routing = bool(enabled)


async def get_broadcast_all(s: AsyncSession, tenant_id: int) -> bool:
    """True — заявка идёт во ВСЕ чаты ВСЕХ менеджеров (макс. охват); False (по
    умолчанию) — только по чатам менеджера, который её написал (per-manager)."""
    t = await s.get(Tenant, tenant_id)
    return bool(t.broadcast_all) if t and t.broadcast_all is not None else False


async def set_broadcast_all(s: AsyncSession, tenant_id: int, enabled: bool) -> None:
    t = await s.get(Tenant, tenant_id)
    if t:
        t.broadcast_all = bool(enabled)


async def get_member_common_permission(s: AsyncSession, tenant_id: int, tg_id: int) -> bool:
    """Разрешён ли тегу #общий у ИМЕННО ЭТОГО менеджера (просьба 04.08 — не общий
    тумблер на всю команду, а per-человека: владелец доверяет тег одному, не даёт
    другому). Владельца эта функция не касается — он вызывается только для
    НЕ-владельцев, у владельца право есть всегда безусловно (проверяется отдельно
    в manager.py)."""
    res = await s.execute(select(TenantMember.can_use_common_tag).where(
        TenantMember.tenant_id == tenant_id, TenantMember.tg_id == int(tg_id)))
    row = res.scalar_one_or_none()
    return bool(row)


async def set_member_common_permission(s: AsyncSession, tenant_id: int, tg_id: int,
                                       enabled: bool) -> bool:
    """True — применилось (сотрудник найден в команде тенанта)."""
    res = await s.execute(select(TenantMember).where(
        TenantMember.tenant_id == tenant_id, TenantMember.tg_id == int(tg_id)))
    row = res.scalar_one_or_none()
    if row is None:
        return False
    row.can_use_common_tag = bool(enabled)
    return True


# --------------------------- subscriptions -----------------------------------
# Бессрочный доступ храним как «оплачено до 2099-12-31». Такой подход не требует
# отдельного поля в БД и совместим со всеми старыми проверками (subscription_active
# просто видит дату в будущем на 70+ лет).
LIFETIME_UNTIL = dt.datetime(2099, 12, 31, tzinfo=dt.timezone.utc)


async def activate_subscription(s: AsyncSession, tenant_id: int, days: int, plan: str = "basic") -> None:
    """days=0 → БЕССРОЧНЫЙ доступ (разовая покупка, доступ навсегда).
    days>0 → продление на этот срок (совместимость со старыми тестами)."""
    res = await s.execute(select(Subscription).where(Subscription.tenant_id == tenant_id))
    sub = res.scalar_one_or_none()
    if sub is None:
        sub = Subscription(tenant_id=tenant_id)
        s.add(sub)
    if days <= 0:
        sub.paid_until = LIFETIME_UNTIL
    else:
        now = dt.datetime.now(dt.timezone.utc)
        cur = _as_aware(sub.paid_until)
        base = cur if (cur and cur > now) else now
        sub.paid_until = base + dt.timedelta(days=days)
    sub.status = SubStatus.active
    sub.plan = plan


async def subscription_active(s: AsyncSession, tenant_id: int) -> bool:
    res = await s.execute(select(Subscription).where(Subscription.tenant_id == tenant_id))
    sub = res.scalar_one_or_none()
    if not sub or sub.status != SubStatus.active or not sub.paid_until:
        return False
    return _as_aware(sub.paid_until) > dt.datetime.now(dt.timezone.utc)


async def is_lifetime(s: AsyncSession, tenant_id: int) -> bool:
    """Разовая покупка «навсегда» отличается от продления на N дней — чтобы кабинет
    писал «доступ без срока», а не «действует до 2099 года» (пугает клиента)."""
    res = await s.execute(select(Subscription).where(Subscription.tenant_id == tenant_id))
    sub = res.scalar_one_or_none()
    if not sub or not sub.paid_until:
        return False
    return _as_aware(sub.paid_until) >= LIFETIME_UNTIL - dt.timedelta(days=1)


# ------------------------------- пробный период ------------------------------
TRIAL_DAYS = 5


async def owner_used_trial(s: AsyncSession, owner_tg_id: int) -> bool:
    """Бесплатный период — ОДИН раз на владельца (по tg_id), чтобы его не фармили
    созданием новых кабинетов."""
    return (await get_setting(s, f"trial_used:{int(owner_tg_id)}", "")) == "1"


async def grant_trial(s: AsyncSession, tenant_id: int, owner_tg_id: int,
                      days: int | None = None) -> bool:
    """Выдать бесплатный период кабинету. True — выдан; False — владелец уже
    использовал триал (тогда только платное подключение).
    days=None → берём текущую настройку админа (get_trial_days), а не хардкод —
    чтобы админ мог поменять срок из панели и он применился сразу же."""
    if await owner_used_trial(s, owner_tg_id):
        return False
    if days is None:
        days = await get_trial_days(s)
    await activate_subscription(s, tenant_id, days=days, plan="trial")
    await set_setting(s, f"trial_used:{int(owner_tg_id)}", "1")
    return True


async def get_trial_days(s: AsyncSession) -> int:
    """Настраиваемый админом срок пробного периода (AppSetting), по умолчанию
    TRIAL_DAYS. Правится из админ-панели командой /trial_days N."""
    raw = await get_setting(s, "platform_trial_days", "")
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return TRIAL_DAYS


async def set_trial_days(s: AsyncSession, days: int) -> None:
    await set_setting(s, "platform_trial_days", str(max(1, int(days))))


SERVICE_TENANT_NAME = "Мои рассылочные аккаунты"


async def get_or_create_service_tenant(s: AsyncSession, owner_tg_id: int) -> Tenant:
    """СЛУЖЕБНАЯ контора владельца сервиса — контейнер для ЕГО собственных
    аккаунтов, с которых уходит реклама продукта холодным контактам.

    Зачем отдельная сущность (просьба 10.08: «нужно, чтобы я авторизовывался под
    своими номерами и делал рассылку с моих номеров»): контакты собираются из
    чатов КОНТОР-КЛИЕНТОВ, но писать этим людям должен владелец сервиса со своих
    трёх номеров, а не клиент со своего. Раньше рассылка шла с аккаунта той же
    конторы, где лид найден, — то есть от чужого лица.

    Аккаунт в модели всегда принадлежит какому-то тенанту, поэтому заводим один
    служебный. В списках клиентских контор он не мешает: у него нет
    бота-кабинета, а панель лидов показывает только конторы с контактами.
    """
    raw = await get_setting(s, "service_tenant_id", "")
    if raw.isdigit():
        t = await s.get(Tenant, int(raw))
        if t is not None:
            return t
    t = await create_tenant(s, owner_tg_id=owner_tg_id,
                            company_name=SERVICE_TENANT_NAME)
    # Подписка нужна, иначе движок сочтёт контору неоплаченной и не поднимет
    # её каналы — а без живых каналов рассылать нечем.
    await activate_subscription(s, t.id, days=3650)
    await set_setting(s, "service_tenant_id", str(t.id))
    return t


async def get_service_tenant_id(s: AsyncSession) -> int:
    raw = await get_setting(s, "service_tenant_id", "")
    return int(raw) if raw.isdigit() else 0


# ─── МОИ РАССЫЛОЧНЫЕ АККАУНТЫ: ссылка на уже существующий, а не копия ───
# Разбор 10.08. Сначала я заводил под них отдельные Account в служебной конторе —
# и владелец сразу упёрся: его номер уже подключён как рабочий в другой конторе,
# add_account отвечал PhoneBusy и отказывал. Требовать привязать тот же номер
# второй раз нельзя: в мессенджере это ОДНО «связанное устройство», две привязки
# выбивают друг друга и ломают уже работающую рассылку заявок.
#
# Поэтому храним не копию аккаунта, а его id: рассылка лидам идёт с УЖЕ живого
# аккаунта, чей бы тенант им ни владел. Один номер — одна сессия.

async def set_lead_sender(s: AsyncSession, platform: Platform, account_id: int) -> None:
    key = platform.value if hasattr(platform, "value") else str(platform)
    await set_setting(s, f"lead_sender_{key}", str(int(account_id)))


async def get_lead_sender(s: AsyncSession, platform: Platform) -> Optional[Account]:
    key = platform.value if hasattr(platform, "value") else str(platform)
    raw = await get_setting(s, f"lead_sender_{key}", "")
    if not raw.isdigit():
        return None
    return await s.get(Account, int(raw))


async def clear_lead_sender(s: AsyncSession, platform: Platform) -> None:
    key = platform.value if hasattr(platform, "value") else str(platform)
    await set_setting(s, f"lead_sender_{key}", "")


async def find_account_by_phone(s: AsyncSession, platform: Platform,
                                phone: str) -> Optional[Account]:
    """Любой аккаунт с этим номером в системе, кому бы он ни принадлежал."""
    phone = (phone or "").strip()
    if not phone:
        return None
    res = await s.execute(select(Account).where(
        Account.platform == platform, Account.phone == phone))
    return res.scalars().first()


async def is_platform_free(s: AsyncSession) -> bool:
    """Глобальный рубильник «весь сервис временно бесплатный» (акция админа):
    новые кабинеты подключаются СРАЗУ без оплаты и БЕЗ траты личного пробного
    периода владельца (это отдельная механика, не «бесплатные N дней» из
    grant_trial — тот остаётся нетронутым на случай, если акцию выключат)."""
    return (await get_setting(s, "platform_free_mode", "0")) == "1"


async def set_platform_free(s: AsyncSession, enabled: bool) -> None:
    await set_setting(s, "platform_free_mode", "1" if enabled else "0")


async def trial_days_left(s: AsyncSession, tenant_id: int) -> int:
    """Сколько ДНЕЙ пробного периода осталось (0 — не триал или истёк). Для подписи
    в кабинете «осталось N дней бесплатно — продлите»."""
    res = await s.execute(select(Subscription).where(Subscription.tenant_id == tenant_id))
    sub = res.scalar_one_or_none()
    if not sub or sub.plan != "trial" or not sub.paid_until:
        return 0
    delta = _as_aware(sub.paid_until) - dt.datetime.now(dt.timezone.utc)
    if delta.total_seconds() <= 0:
        return 0
    return delta.days + 1  # округляем вверх: «остался 1 день» вместо «0»


# ------------------------------- accounts ------------------------------------
async def add_account(
    s: AsyncSession, tenant_id: int, platform: Platform, phone: str,
    label: str = "", is_source: bool = False, proxy: str = "",
    manager_tg_id: Optional[int] = None,
) -> Account:
    """Get-or-create: повторное подключение того же номера переиспользует аккаунт
    (иначе UNIQUE(tenant, platform, phone) роняет обработчик).

    ОДИН НОМЕР — ОДНА КОНТОРА: если этот же номер уже подключён в другом тенанте,
    бросаем PhoneBusy. Иначе два сокета выбивают друг друга (440 → 401) и рассылка
    ложится у обоих — так в боевом логе и набралось 134 разлогина.

    manager_tg_id — кто из команды подключает аккаунт (заявки с него пойдут по ЕГО
    группам). Проставляется при первом подключении и если ещё не задан."""
    phone = phone.strip()
    busy_in = await phone_owner_tenant(s, platform, phone, exclude_tenant_id=tenant_id)
    if busy_in is not None:
        raise PhoneBusy(f"номер {phone} уже подключён в другой компании (id {busy_in})")
    res = await s.execute(
        select(Account).where(
            Account.tenant_id == tenant_id, Account.platform == platform, Account.phone == phone,
        )
    )
    acc = res.scalar_one_or_none()
    if acc is not None:
        # Переподключение: НЕ трогаем секрет и статус живого аккаунта.
        # Раньше здесь стирались session_enc и status ДО успешного нового логина —
        # если клиент бросал диалог или Telegram не присылал код, рабочий аккаунт
        # оставался без сессии, и после рестарта воркер не поднимался (тихий простой,
        # заявки переставали ловиться). Сессия перезапишется по ФАКТУ успеха
        # (set_account_secret + статус active в _finish_*_login).
        acc.label = label or acc.label or phone
        acc.is_source = is_source or acc.is_source
        if proxy:
            acc.proxy = proxy
        if manager_tg_id and not acc.manager_tg_id:
            acc.manager_tg_id = int(manager_tg_id)
        return acc
    acc = Account(
        tenant_id=tenant_id, platform=platform, phone=phone,
        label=label or phone, is_source=is_source, proxy=proxy,
        status=AccountStatus.pending,
        manager_tg_id=int(manager_tg_id) if manager_tg_id else None,
    )
    s.add(acc)
    await s.flush()
    return acc


async def account_manager_map(s: AsyncSession, tenant_id: int) -> dict:
    """{account_id: manager_tg_id или None} — для маршрутизации заявок по менеджеру."""
    res = await s.execute(select(Account.id, Account.manager_tg_id)
                          .where(Account.tenant_id == tenant_id))
    return {row[0]: row[1] for row in res.all()}


async def set_account_self_uid(s: AsyncSession, account_id: int, self_uid: str) -> None:
    """Запомнить собственный user-id аккаунта в мессенджере (для атрибуции автора
    заявки). Пишем только при изменении — лишних UPDATE не делаем."""
    acc = await s.get(Account, account_id)
    if acc is not None and self_uid and acc.self_uid != str(self_uid):
        acc.self_uid = str(self_uid)


async def account_by_self_uid(
    s: AsyncSession, tenant_id: int, self_uid: str,
    platform: Optional[Platform] = None,
) -> Optional[int]:
    """Найти АКТИВНЫЙ аккаунт тенанта, чей собственный user-id == self_uid отправителя.
    Так опознаём менеджера, написавшего заявку в общий чат-источник. Приоритет —
    активному аккаунту (у переподключённого номера в БД может быть строка-дубль).
    Возвращает account_id или None."""
    if not self_uid:
        return None
    q = select(Account.id, Account.status).where(
        Account.tenant_id == tenant_id, Account.self_uid == str(self_uid))
    if platform is not None:
        q = q.where(Account.platform == platform)
    rows = (await s.execute(q)).all()
    if not rows:
        return None
    for aid, status in rows:
        if status == AccountStatus.active:
            return aid
    return rows[0][0]


async def set_account_secret(
    s: AsyncSession, account_id: int, *, session: str | None = None,
    cloud_password: str | None = None,
) -> None:
    acc = await s.get(Account, account_id)
    if not acc:
        return
    if session is not None:
        acc.session_enc = crypto.box().encrypt(session)
    if cloud_password is not None:
        acc.cloud_password_enc = crypto.box().encrypt(cloud_password)


async def get_account_session(s: AsyncSession, account_id: int) -> str:
    acc = await s.get(Account, account_id)
    return crypto.box().decrypt(acc.session_enc) if (acc and acc.session_enc) else ""


async def set_device_fp(s: AsyncSession, account_id: int, fp: str) -> None:
    """Зафиксировать «устройство» аккаунта — ОДИН раз, при логине.

    Перезаписи существующего значения тут нет намеренно: сменить устройство у
    живой сессии значит показать мессенджеру, что телефон вдруг стал другой
    моделью. Хотим сменить осознанно — сначала переподключить номер.
    """
    acc = await s.get(Account, account_id)
    if acc is not None and not (acc.device_fp or ""):
        acc.device_fp = fp


async def get_device_fp(s: AsyncSession, account_id: int) -> str:
    acc = await s.get(Account, account_id)
    return (acc.device_fp or "") if acc else ""


async def get_account_cloud_password(s: AsyncSession, account_id: int) -> str:
    acc = await s.get(Account, account_id)
    return crypto.box().decrypt(acc.cloud_password_enc) if (acc and acc.cloud_password_enc) else ""


async def set_account_status(s: AsyncSession, account_id: int, status: AccountStatus) -> None:
    acc = await s.get(Account, account_id)
    if acc:
        acc.status = status


async def remove_account(s: AsyncSession, account_id: int, tenant_id: Optional[int] = None) -> bool:
    """Полностью отвязать аккаунт от конторы: удалить его группы-получатели и сам
    аккаунт. tenant_id (если задан) страхует от удаления чужого аккаунта.
    Возвращает True, если аккаунт был и удалён."""
    acc = await s.get(Account, account_id)
    if acc is None or (tenant_id is not None and acc.tenant_id != tenant_id):
        return False
    # группы этого аккаунта: удаляем (иначе висячий account_id и дубли получателей)
    await s.execute(delete(DestGroup).where(DestGroup.account_id == account_id))
    await s.delete(acc)
    return True


async def list_accounts(s: AsyncSession, tenant_id: int, platform: Optional[Platform] = None) -> list[Account]:
    q = select(Account).where(Account.tenant_id == tenant_id)
    if platform:
        q = q.where(Account.platform == platform)
    res = await s.execute(q)
    return list(res.scalars().all())


# ------------------------------- sources -------------------------------------
async def set_source(s: AsyncSession, tenant_id: int, platform: Platform, chat_id: str,
                     title: str, invite: str = "") -> SourceChat:
    """ЗАМЕНИТЬ источник платформы (один источник на платформу). Иначе повторный выбор
    источника добавлял вторую группу → заявки ловились из нескольких групп = спам.
    invite — ссылка-приглашение (если бот создавал группу), чтобы потом ПЕРЕЙТИ в неё."""
    # Сохраняем прежнюю ссылку, если новую не передали (напр. просто переназначаем источник).
    old = (await s.execute(select(SourceChat).where(
        SourceChat.tenant_id == tenant_id, SourceChat.platform == platform))).scalar_one_or_none()
    keep_invite = invite or (old.invite_link if old else "")
    await s.execute(delete(SourceChat).where(
        SourceChat.tenant_id == tenant_id, SourceChat.platform == platform))
    await s.flush()
    src = SourceChat(tenant_id=tenant_id, platform=platform, chat_id=str(chat_id),
                     title=title, invite_link=keep_invite)
    s.add(src)
    await s.flush()
    return src


async def list_sources(s: AsyncSession, tenant_id: int) -> list[SourceChat]:
    res = await s.execute(select(SourceChat).where(SourceChat.tenant_id == tenant_id))
    return list(res.scalars().all())


async def set_report_chat(s: AsyncSession, tenant_id: int, platform: Platform, chat_id: str,
                          title: str, invite: str = "") -> None:
    res = await s.execute(select(ReportChat).where(ReportChat.tenant_id == tenant_id))
    rc = res.scalar_one_or_none()
    if rc is None:
        s.add(ReportChat(tenant_id=tenant_id, platform=platform, chat_id=str(chat_id),
                         title=title, invite_link=invite))
    else:
        rc.platform = platform
        rc.chat_id = str(chat_id)
        rc.title = title
        if invite:  # не затираем прежнюю ссылку пустой при обычном переназначении
            rc.invite_link = invite
    await s.flush()


async def get_report_chat(s: AsyncSession, tenant_id: int) -> Optional[ReportChat]:
    res = await s.execute(select(ReportChat).where(ReportChat.tenant_id == tenant_id))
    return res.scalar_one_or_none()


# ------------------------------ categories -----------------------------------
async def add_category(s: AsyncSession, tenant_id: int, name: str, keywords: list[str]) -> Category:
    c = Category(tenant_id=tenant_id, name=name.strip(), keywords=[k.strip().lower() for k in keywords if k.strip()])
    s.add(c)
    await s.flush()
    return c


async def list_categories(s: AsyncSession, tenant_id: int) -> list[Category]:
    res = await s.execute(select(Category).where(Category.tenant_id == tenant_id))
    return list(res.scalars().all())


# ------------------- бот-маркетплейс подписок (просьба 04.08) ----------------
# Прототип по образцу конкурента Yellty: человек подписывается на категории
# техники в ОТДЕЛЬНОМ боте и получает заявки этой категории личным сообщением,
# а не через групповые чаты. Пока стоит рядом с основным движком, не внутри
# него — задел на интеграцию позже.
async def mkt_ensure_subscriber(s: AsyncSession, tg_id: int, tenant_id: int,
                                display_name: str = "") -> None:
    row = await s.get(MarketplaceSubscriber, tg_id)
    if row is None:
        s.add(MarketplaceSubscriber(tg_id=int(tg_id), tenant_id=tenant_id,
                                    display_name=display_name[:120]))
    elif display_name and row.display_name != display_name:
        row.display_name = display_name[:120]


async def mkt_my_subscriptions(s: AsyncSession, tg_id: int) -> set[int]:
    """Category id, на которые подписан этот tg_id."""
    res = await s.execute(select(MarketplaceSubscription.category_id)
                          .where(MarketplaceSubscription.tg_id == int(tg_id)))
    return {r[0] for r in res.all()}


async def mkt_toggle_subscription(s: AsyncSession, tg_id: int, category_id: int) -> bool:
    """Тап по категории — переключатель. True — теперь ПОДПИСАН, False — теперь
    ОТПИСАН (была подписка, сняли)."""
    res = await s.execute(select(MarketplaceSubscription).where(
        MarketplaceSubscription.tg_id == int(tg_id),
        MarketplaceSubscription.category_id == int(category_id)))
    row = res.scalar_one_or_none()
    if row is not None:
        await s.delete(row)
        return False
    s.add(MarketplaceSubscription(tg_id=int(tg_id), category_id=int(category_id)))
    return True


async def mkt_subscribers_for_category(s: AsyncSession, category_id: int) -> list[int]:
    """tg_id всех, кто подписан на эту категорию — кому пушить новую заявку."""
    res = await s.execute(select(MarketplaceSubscription.tg_id)
                          .where(MarketplaceSubscription.category_id == int(category_id)))
    return [r[0] for r in res.all()]


async def mkt_subscriber_count(s: AsyncSession, tenant_id: int) -> int:
    res = await s.execute(select(func.count()).select_from(MarketplaceSubscriber)
                          .where(MarketplaceSubscriber.tenant_id == tenant_id))
    return int(res.scalar() or 0)


# ---------------------- лиды из чатов спецтехники (просьба 06.08) ------------
# Импорт ТОЛЬКО читает историю чата и запоминает авторов — никому ничего не
# отправляет. Рассылка по лидам (если решат делать) — отдельный, осознанный шаг.
def normalize_phone(value) -> str:
    """Только цифры, российские номера к виду 7XXXXXXXXXX.

    Нужно, чтобы ОДИН человек, пришедший из WhatsApp (там id — это телефон) и
    из Telegram (там телефон отдаётся не всегда), не считался двумя лидами.
    """
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if len(digits) == 11 and digits[0] == "8":
        digits = "7" + digits[1:]
    if len(digits) == 10:
        digits = "7" + digits
    return digits


async def upsert_max_lead(s: AsyncSession, tenant_id: int, external_id: str,
                          display_name: str, source_chat_id: str,
                          source_chat_title: str, sample_text: str,
                          msg_count: int,
                          platform: Platform = Platform.max,
                          account_id: Optional[int] = None,
                          phone: str = "", username: str = "") -> bool:
    """True — это НОВЫЙ лид (добавлен впервые); False — уже был, только обновили
    счётчик/пример текста.

    Дедупликация двухступенчатая:
      1) точное совпадение (платформа + id внутри платформы);
      2) совпадение по ТЕЛЕФОНУ на любой другой платформе — один и тот же
         человек, увиденный в WhatsApp и в Telegram, остаётся одной строкой
         (иначе рассылка написала бы ему дважды).
    """
    ext = str(external_id)
    res = await s.execute(select(MaxLead).where(
        MaxLead.tenant_id == tenant_id,
        MaxLead.platform == platform,
        MaxLead.external_id == ext))
    row = res.scalar_one_or_none()

    norm_phone = normalize_phone(phone)
    if row is None and norm_phone:
        res2 = await s.execute(select(MaxLead).where(
            MaxLead.tenant_id == tenant_id, MaxLead.phone == norm_phone))
        row = res2.scalars().first()

    if row is None:
        s.add(MaxLead(tenant_id=tenant_id, platform=platform, account_id=account_id,
                      external_id=ext, phone=norm_phone, username=(username or "")[:64],
                      display_name=(display_name or "")[:200],
                      source_chat_id=source_chat_id,
                      source_chat_title=(source_chat_title or "")[:200],
                      sample_text=(sample_text or "")[:300], msg_count=msg_count))
        return True
    row.msg_count = max(row.msg_count, msg_count)
    if display_name and not row.display_name:
        row.display_name = display_name[:200]
    if sample_text:
        row.sample_text = sample_text[:300]
    # Телефон и ник дописываем, когда их узнали позже: лид мог прийти из чата,
    # где платформа контакт не показывала, а со второго канала — показала.
    if norm_phone and not row.phone:
        row.phone = norm_phone
    if username and not row.username:
        row.username = username[:64]
    if account_id and row.account_id is None:
        row.account_id = account_id
    return False


async def list_max_leads(s: AsyncSession, tenant_id: int,
                         only_uncontacted: bool = False,
                         platform: Optional[Platform] = None,
                         by_activity: bool = False) -> list[MaxLead]:
    """by_activity=True — сначала те, кто ЧАЩЕ пишет в рабочих чатах.

    Для рассылки порядок решает: дневной лимит съедается первыми в списке, и
    раньше ими оказывались просто самые свежие контакты. Активный автор заявок
    страдает от ручного копипаста сильнее всех и отвечает охотнее — решение
    владельца 11.08 писать в первую очередь им. Для выгрузки таблицей порядок
    остаётся прежним (новые сверху) — там человек ищет глазами свежее."""
    q = select(MaxLead).where(MaxLead.tenant_id == tenant_id)
    if only_uncontacted:
        q = q.where(MaxLead.contacted_at.is_(None))
    if platform is not None:
        q = q.where(MaxLead.platform == platform)
    if by_activity:
        q = q.order_by(MaxLead.msg_count.desc(), MaxLead.first_seen_at.desc())
    else:
        q = q.order_by(MaxLead.first_seen_at.desc())
    res = await s.execute(q)
    return list(res.scalars().all())


def looks_like_bot(display_name: str = "", username: str = "") -> bool:
    """Похоже ли, что «лид» — это бот, а не человек.

    В чатах спецтехники сидят диспетчерские боты, и пишут они больше живых
    людей: на живой базе 11.08 в топе активности стояли Vovdi2_bot и Vovdi3_bot
    со 100 сообщениями каждый. Раз рассылка идёт сначала самым активным, такие
    записи съедали бы дневной лимит вместо реальных заказчиков — и ответа от
    них не будет никогда. Telegram-сбор ботов уже отсекает по флагу аккаунта,
    в MAX такого флага нет, поэтому смотрим на имя."""
    for raw in (username or "", display_name or ""):
        low = raw.strip().lower().rstrip(" .!")
        if not low:
            continue
        if low.endswith("_bot") or low.endswith("бот"):
            return True
        # «Vovdi3_bot», «dispatch bot», «АвтоБот» — но не «Бот» внутри слова
        # («Ботинок», «Боташев»), поэтому смотрим только на окончание строки.
        if low.endswith("bot") and len(low) > 4:
            return True
    return False


async def count_new_leads_since(s: AsyncSession, tenant_id: int, since) -> int:
    """Сколько контактов появилось начиная с момента since (для суточного дайджеста)."""
    res = await s.execute(select(MaxLead).where(
        MaxLead.tenant_id == tenant_id, MaxLead.first_seen_at >= since))
    return len(list(res.scalars().all()))


def leads_to_xlsx(leads) -> bytes:
    """База контактов готовой таблицей Excel.

    Почему не CSV (замечание владельца 10.08 — «выгружается, но непонятно»):
    Excel в русской локали открывает CSV, ориентируясь на системный разделитель
    списка, и файл с «;» часто сваливается в ОДИН столбец — читать невозможно.
    XLSX открывается одинаково везде: колонки на месте, шапка закреплена,
    фильтры включены, ширины подобраны.
    """
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    titles = {"max": "MAX", "telegram": "Telegram", "whatsapp": "WhatsApp"}
    wb = Workbook()
    ws = wb.active
    ws.title = "Контакты"

    head = ["Мессенджер", "Имя", "Телефон", "Ник", "Чат-источник",
            "Сообщений", "Впервые увиден", "Писали", "Пример сообщения"]
    ws.append(head)
    head_font = Font(name="Arial", bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="1C2831")
    for c in ws[1]:
        c.font, c.fill = head_font, head_fill
        c.alignment = Alignment(vertical="center")
    ws.row_dimensions[1].height = 22

    body = Font(name="Arial")
    for l in leads:
        pf = l.platform.value if hasattr(l.platform, "value") else str(l.platform)
        ws.append([
            titles.get(pf, pf),
            l.display_name or "",
            # Телефон как ТЕКСТ: иначе Excel съедает «+» и ведущие цифры,
            # и номер превращается в число вроде 7,9991E+10.
            ("+" + l.phone) if l.phone else "",
            ("@" + l.username) if l.username else "",
            l.source_chat_title or "",
            int(l.msg_count or 0),
            l.first_seen_at.strftime("%d.%m.%Y") if l.first_seen_at else "",
            "да" if l.contacted_at else "нет",
            (l.sample_text or "").replace("\n", " ")[:200],
        ])
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.font = body
        row[2].number_format = "@"          # телефон — текстом
        row[8].alignment = Alignment(wrap_text=False)

    for col, width in enumerate([12, 26, 16, 18, 30, 11, 16, 9, 60], start=1):
        ws.column_dimensions[get_column_letter(col)].width = width
    ws.freeze_panes = "A2"                  # шапка не уезжает при прокрутке
    ws.auto_filter.ref = f"A1:I{ws.max_row}"

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def leads_to_csv(leads) -> bytes:
    """База контактов таблицей для Excel. Одно место на все вызовы (кабинет,
    суточный дайджест), чтобы колонки не разъехались между ними."""
    titles = {"max": "MAX", "telegram": "Telegram", "whatsapp": "WhatsApp"}

    def cell(v) -> str:
        # ; — разделитель, перевод строки рвёт строку таблицы: и то и другое
        # реально встречается в именах и в тексте сообщений.
        return str(v or "").replace(";", ",").replace("\n", " ").replace("\r", " ").strip()

    rows = ["мессенджер;имя;телефон;ник;чат;сообщений;впервые_увиден;писали;пример_сообщения"]
    for l in leads:
        pf = l.platform.value if hasattr(l.platform, "value") else str(l.platform)
        rows.append(";".join([
            titles.get(pf, pf),
            cell(l.display_name),
            cell(("+" + l.phone) if l.phone else ""),
            cell(("@" + l.username) if l.username else ""),
            cell(l.source_chat_title),
            str(l.msg_count),
            l.first_seen_at.strftime("%d.%m.%Y") if l.first_seen_at else "",
            "да" if l.contacted_at else "нет",
            cell(l.sample_text)[:200],
        ]))
    return ("﻿" + "\n".join(rows)).encode("utf-8")   # BOM — Excel и кириллица


async def count_leads_by_platform(s: AsyncSession, tenant_id: int) -> dict:
    """{платформа: сколько} — для отчёта владельцу после суточного сбора."""
    res = await s.execute(select(MaxLead).where(MaxLead.tenant_id == tenant_id))
    out: dict = {}
    for row in res.scalars().all():
        key = row.platform.value if hasattr(row.platform, "value") else str(row.platform)
        out[key] = out.get(key, 0) + 1
    return out


async def mark_lead_contacted(s: AsyncSession, lead_id: int) -> None:
    row = await s.get(MaxLead, lead_id)
    if row is not None:
        now = dt.datetime.now(dt.timezone.utc)
        # contacted_at — ПЕРВОЕ касание, его не перезаписываем: на него завязаны
        # выборки «кому ещё не писали» и суточный дайджест.
        if row.contacted_at is None:
            row.contacted_at = now
        row.last_touch_at = now
        row.touch_count = int(row.touch_count or 0) + 1


# Через сколько дней уместно напомнить о себе второй раз. 0 — второе касание
# выключено (так сейчас и есть: поведение рассылки не меняется, пока владелец
# сам не включит).
SECOND_TOUCH_DAYS_KEY = "lead_second_touch_days"


async def get_second_touch_days(s: AsyncSession) -> int:
    try:
        return int(await get_setting(s, SECOND_TOUCH_DAYS_KEY, "0") or 0)
    except ValueError:
        return 0


async def set_second_touch_days(s: AsyncSession, days: int) -> None:
    await set_setting(s, SECOND_TOUCH_DAYS_KEY, str(max(0, int(days))))


async def leads_for_second_touch(s: AsyncSession, tenant_id: int,
                                 days: int) -> list[MaxLead]:
    """Кому пора напомнить о себе второй раз.

    Условия жёсткие намеренно: писали ровно один раз, с того дня прошло не
    меньше `days`, и человек не ответил (ответившие переводятся в клиенты
    руками — автоматически мы этого пока не знаем). Третьего касания нет
    вообще: два сообщения — это предложение, дальше начинается навязчивость,
    за которую блокируют номер.
    """
    if days <= 0:
        return []
    edge = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    res = await s.execute(select(MaxLead).where(
        MaxLead.tenant_id == tenant_id,
        MaxLead.contacted_at.is_not(None),
        MaxLead.touch_count == 1,
    ))
    out = []
    for l in res.scalars().all():
        last = _as_aware(l.last_touch_at or l.contacted_at)
        if last is not None and last <= edge:
            out.append(l)
    return out


# ──────────────────── отклики на заявки (кто ответил) ────────────────────────
# Отслеживание выключено по умолчанию: пока не включат, мы не пишем в БД лишних
# строк на каждое отправленное сообщение (у активного клиента это 800+ в сутки).
TRACK_REPLIES_KEY = "track_replies"


async def get_track_replies(s: AsyncSession) -> bool:
    return (await get_setting(s, TRACK_REPLIES_KEY, "0")) == "1"


async def set_track_replies(s: AsyncSession, enabled: bool) -> None:
    await set_setting(s, TRACK_REPLIES_KEY, "1" if enabled else "0")


async def remember_sent(s: AsyncSession, tenant_id: int, platform: Platform,
                        refs: list[dict], request_msg_id: str = "",
                        manager_tg_id: Optional[int] = None) -> int:
    """Запомнить разосланные сообщения, чтобы потом узнать ответы на них."""
    n = 0
    for r in refs or []:
        gid, ref = str(r.get("group_id") or ""), str(r.get("ref") or "")
        if not gid or not ref:
            continue
        s.add(SentMessage(tenant_id=tenant_id, platform=platform, chat_id=gid,
                          msg_ref=ref, request_msg_id=str(request_msg_id or ""),
                          manager_tg_id=manager_tg_id))
        n += 1
    return n


async def match_reply(s: AsyncSession, platform: Platform, chat_id: str,
                      quoted_ref: str) -> Optional[SentMessage]:
    """Наше ли это сообщение процитировали."""
    res = await s.execute(select(SentMessage).where(
        SentMessage.platform == platform,
        SentMessage.chat_id == str(chat_id),
        SentMessage.msg_ref == str(quoted_ref),
    ))
    return res.scalars().first()


async def add_reply(s: AsyncSession, tenant_id: int, platform: Platform,
                    chat_id: str, reply_ref: str, request_msg_id: str = "",
                    author: str = "", author_id: str = "", text: str = "",
                    chat_title: str = "") -> bool:
    """Записать отклик. False — такой уже был (повторный опрос воркера)."""
    dup = await s.execute(select(RequestReply).where(
        RequestReply.platform == platform,
        RequestReply.chat_id == str(chat_id),
        RequestReply.reply_ref == str(reply_ref),
    ))
    if dup.scalars().first() is not None:
        return False
    s.add(RequestReply(
        tenant_id=tenant_id, platform=platform, chat_id=str(chat_id),
        reply_ref=str(reply_ref), request_msg_id=str(request_msg_id or ""),
        author=(author or "")[:200], author_id=(author_id or "")[:80],
        text=(text or "")[:500], chat_title=(chat_title or "")[:200]))
    return True


async def new_replies(s: AsyncSession, tenant_id: int) -> list[RequestReply]:
    """Отклики, о которых владельцу ещё не сообщали."""
    res = await s.execute(select(RequestReply).where(
        RequestReply.tenant_id == tenant_id,
        RequestReply.notified.is_(False),
    ).order_by(RequestReply.created_at))
    return list(res.scalars().all())


async def mark_replies_notified(s: AsyncSession, ids: list[int]) -> None:
    for i in ids or []:
        r = await s.get(RequestReply, i)
        if r is not None:
            r.notified = True


async def count_replies_since(s: AsyncSession, tenant_id: int, since) -> int:
    res = await s.execute(select(RequestReply).where(
        RequestReply.tenant_id == tenant_id))
    return sum(1 for r in res.scalars().all()
               if (_as_aware(r.created_at) or since) >= since)


async def purge_old_sent(s: AsyncSession, days: int = 3) -> int:
    """Убрать старые записи об отправленных сообщениях.

    Смысл хранить есть, только пока по заявке могут ответить. Без уборки таблица
    растёт примерно на 800 строк в сутки на одного активного клиента."""
    edge = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    res = await s.execute(select(SentMessage))
    n = 0
    for row in res.scalars().all():
        if (_as_aware(row.sent_at) or edge) < edge:
            await s.delete(row)
            n += 1
    return n


# ─────────────────────── тихие часы (ночная тишина) ──────────────────────────
# Часовой пояс, в котором заданы тихие часы. Клиенты — Москва и область, а
# сервер живёт в UTC: без сдвига «22:00» превратилось бы в час дня по Москве.
QUIET_TZ_OFFSET_HOURS = 3


async def get_quiet_hours(s: AsyncSession, tenant_id: int) -> tuple[int, int]:
    """(начало, конец) тихих часов по местному времени. (0, 0) — выключено."""
    t = await s.get(Tenant, tenant_id)
    if t is None:
        return (0, 0)
    return (int(getattr(t, "quiet_from", 0) or 0), int(getattr(t, "quiet_to", 0) or 0))


async def set_quiet_hours(s: AsyncSession, tenant_id: int, start: int, end: int) -> bool:
    """Задать тихие часы. start == end (например 0 и 0) — выключить."""
    t = await s.get(Tenant, tenant_id)
    if t is None:
        return False
    t.quiet_from = max(0, min(23, int(start)))
    t.quiet_to = max(0, min(23, int(end)))
    return True


def _local_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=QUIET_TZ_OFFSET_HOURS)


def in_quiet_hours(start: int, end: int, now_local: Optional[dt.datetime] = None) -> bool:
    """Идут ли сейчас тихие часы. Окно может переходить через полночь (22→8)."""
    if start == end:
        return False                      # выключено
    h = (now_local or _local_now()).hour
    if start < end:                       # например 1→6
        return start <= h < end
    return h >= start or h < end          # например 22→8


def next_send_time(end_hour: int, now_local: Optional[dt.datetime] = None) -> dt.datetime:
    """Ближайшее наступление конца тихих часов — в UTC, как хранит база."""
    local = now_local or _local_now()
    target = local.replace(hour=end_hour, minute=0, second=0, microsecond=0)
    if target <= local:
        target += dt.timedelta(days=1)
    return target - dt.timedelta(hours=QUIET_TZ_OFFSET_HOURS)


async def add_delayed_request(s: AsyncSession, tenant_id: int, chat_id, message_id,
                              text: str, send_after: dt.datetime,
                              manager_tg_id: Optional[int] = None,
                              source_account_id: Optional[int] = None) -> DelayedRequest:
    row = DelayedRequest(
        tenant_id=tenant_id, chat_id=str(chat_id), message_id=str(message_id),
        text=text, send_after=send_after, manager_tg_id=manager_tg_id,
        source_account_id=source_account_id)
    s.add(row)
    await s.flush()
    return row


async def due_delayed_requests(s: AsyncSession) -> list[DelayedRequest]:
    """Заявки, чьё рабочее окно уже наступило и которые ещё не отправлены."""
    now = dt.datetime.now(dt.timezone.utc)
    res = await s.execute(select(DelayedRequest).where(
        DelayedRequest.sent_at.is_(None),
        DelayedRequest.cancelled.is_(False),
    ).order_by(DelayedRequest.send_after))
    return [r for r in res.scalars().all()
            if (_as_aware(r.send_after) or now) <= now]


async def mark_delayed_sent(s: AsyncSession, row_id: int) -> None:
    r = await s.get(DelayedRequest, row_id)
    if r is not None:
        r.sent_at = dt.datetime.now(dt.timezone.utc)


async def cancel_delayed(s: AsyncSession, row_id: int, tenant_id: Optional[int] = None) -> bool:
    r = await s.get(DelayedRequest, row_id)
    if r is None or (tenant_id is not None and r.tenant_id != tenant_id):
        return False
    if r.sent_at is not None:
        return False                      # уже ушла — отменять нечего
    r.cancelled = True
    return True


async def pending_delayed(s: AsyncSession, tenant_id: int) -> list[DelayedRequest]:
    """Что сейчас лежит в очереди до утра у этой конторы."""
    res = await s.execute(select(DelayedRequest).where(
        DelayedRequest.tenant_id == tenant_id,
        DelayedRequest.sent_at.is_(None),
        DelayedRequest.cancelled.is_(False),
    ).order_by(DelayedRequest.send_after))
    return list(res.scalars().all())


DEFAULT_SECOND_TOUCH_TEXT = (
    "Привет, писал вам на днях про бота для рассылки заявок))\n\n"
    "Если не до того было — вот коротко: заявка пишется один раз и сама уходит "
    "по нужным чатам в MAX, WhatsApp и Telegram. За неделю у клиентов через него "
    "ушло больше 1600 сообщений.\n\n"
    "Тут подробнее: kran365.ru/rosilka\n\n"
    "Если не интересно — просто скажите, больше не побеспокою: {bot}"
)


async def get_second_touch_text(s: AsyncSession) -> str:
    return await get_setting(s, "lead_second_touch_text", "") or DEFAULT_SECOND_TOUCH_TEXT


async def set_second_touch_text(s: AsyncSession, text: str) -> None:
    await set_setting(s, "lead_second_touch_text", text.strip()[:900])


# ------------------- авто-оффер лидам из чатов спецтехники (06.08) -----------
# Текст согласован с владельцем 17.08 — тот же, что уходит вручную с
# приложенным КП (kp/текст_для_рассылки.md), но БЕЗ строки «прикладываю КП»:
# у автоматики нет способа приложить файл к холодной личке (send_dm — только
# текст ни у одного адаптера), обещать вложение здесь значит его не выполнить.
# {personal} — САМ является приветствием (см. _HELLO_ACTIVE/_HELLO_PLAIN ниже,
# каждая строка уже заканчивается на "\n\n"), отдельного "Здравствуйте!" перед
# ним быть не должно — иначе два приветствия подряд.
DEFAULT_LEAD_OFFER_TEXT = (
    "{personal}"
    "Сделали сервис, который сам рассылает заявку по профильным чатам сразу "
    "в WhatsApp, Telegram и MAX — пишете один раз боту, дальше он сам, без "
    "ручного копирования. И всё бесплатно))\n\n"
    "Живые цифры и разбор, как это работает: kran365.ru/rosilka\n\n"
    "Подключайтесь, будем рады вас видеть)\n\n"
    "Телеграм бот: {bot}, через которого создаётся ваш личный рассыльщик"
)



# Первые строки холодного письма. Разные, чтобы двое из одного чата не получили
# слово в слово одинаковое сообщение — так рассылка перестаёт читаться как
# рассылка. Название чата НЕ упоминаем: правка владельца 11.08 — «человек может
# напрячься, откуда мы знаем, где он пишет».
_HELLO_ACTIVE = [
    "Привет, вижу вас в чатах по спецтехнике, вы там из самых активных))",
    "Привет, смотрю вы плотно работаете с заявками в чатах))",
    "Привет, вижу вы много заявок даёте в чатах по технике))",
]
_HELLO_PLAIN = [
    "Привет, видел ваши сообщения в чатах по спецтехнике)",
    "Привет, видел что вы работаете с заявками по технике)",
    "Привет, заметил вас в чатах по спецтехнике)",
]


def lead_hello(msg_count: int, seed: str = "") -> str:
    """Неформальное приветствие, разное у разных адресатов.

    Выбор ДЕТЕРМИНИРОВАННЫЙ по seed (id лида): один и тот же человек при
    повторной отправке увидит ту же фразу, а не новую — иначе выглядит как
    попытка обмануть фильтры. Активному — свой набор, остальным — мягче."""
    pool = _HELLO_ACTIVE if (msg_count or 0) >= 3 else _HELLO_PLAIN
    idx = (sum(ord(c) for c in str(seed)) if seed else 0) % len(pool)
    return pool[idx] + "\n\n"


def lead_personal_line(msg_count: int, source_chat_title: str) -> str:
    """Строка персонализации оффера (просьба 06.08: «видел ваши сообщения
    часто в чате, поэтому вам и предлагаю как активному пользователю») — на
    РЕАЛЬНЫХ данных лида (msg_count из fetch_senders), а не одна и та же
    фраза всем подряд: активному автору — «часто пишете», разовому — мягче."""
    chat = f" «{source_chat_title.strip()}»" if source_chat_title.strip() else ""
    if msg_count >= 3:
        return (f"Вижу, что вы часто пишете в чате{chat} — предлагаю в первую "
                f"очередь как активному участнику.\n\n")
    return f"Увидел(а) ваше сообщение в чате{chat} — думаю, будет полезно.\n\n"
# Дефолт для НОВЫХ тенантов, которые ещё не настраивали лимит сами (не путать
# с лимитом Ильи — тот выставлен явно через /leads_cap 100, просьба 06.08).
# Новый тенант получает осторожный дефолт, а не сразу боевой объём.
DEFAULT_LEAD_DAILY_CAP = 8


async def get_lead_offer_text(s: AsyncSession) -> str:
    return await get_setting(s, "lead_offer_text", "") or DEFAULT_LEAD_OFFER_TEXT


async def set_lead_offer_text(s: AsyncSession, text: str) -> None:
    await set_setting(s, "lead_offer_text", text.strip()[:900])


async def is_lead_outreach_enabled(s: AsyncSession, tenant_id: int) -> bool:
    # Просьба 06.08: владелец явно попросил автоотправку — по умолчанию ВКЛ,
    # но с жёстким дневным лимитом (см. get_lead_daily_cap) и лёгким тумблером
    # /leads_pause, чтобы можно было остановить без вмешательства разработчика.
    return (await get_setting(s, f"lead_outreach_enabled:{tenant_id}", "1")) == "1"


async def set_lead_outreach_enabled(s: AsyncSession, tenant_id: int, enabled: bool) -> None:
    await set_setting(s, f"lead_outreach_enabled:{tenant_id}", "1" if enabled else "0")


async def get_lead_daily_cap(s: AsyncSession, tenant_id: int) -> int:
    raw = await get_setting(s, f"lead_daily_cap:{tenant_id}", "")
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return DEFAULT_LEAD_DAILY_CAP


async def set_lead_daily_cap(s: AsyncSession, tenant_id: int, cap: int) -> None:
    await set_setting(s, f"lead_daily_cap:{tenant_id}", str(max(1, int(cap))))


# ПОРОГ АКТИВНОСТИ КОНТАКТА (просьба владельца 18.08).
# В базе тенанта 3 из 2315 контактов 1143 написали в чат ВСЕГО ОДИН РАЗ —
# случайные прохожие, а 234 человека написали 10 и больше: это работающие
# диспетчеры и владельцы техники. Владелец посмотрел на разбивку и сказал
# «вот давай им рассылать». Смысл двойной: качество аудитории выше, а объём
# в десять раз меньше — значит меньше шансов упереться в ограничение
# мессенджера на холодную личку (в тот день Telegram останавливал рассылку
# после первых сообщений).
# 0 = слать всем (прежнее поведение), настройка на контору.
DEFAULT_LEAD_MIN_MSGS = 0


async def get_lead_min_msgs(s: AsyncSession, tenant_id: int) -> int:
    raw = await get_setting(s, f"lead_min_msgs:{tenant_id}", "")
    if raw.isdigit():
        return int(raw)
    return DEFAULT_LEAD_MIN_MSGS


async def set_lead_min_msgs(s: AsyncSession, tenant_id: int, n: int) -> None:
    await set_setting(s, f"lead_min_msgs:{tenant_id}", str(max(0, int(n))))


# Пауза между холодными ЛИЧНЫМИ сообщениями лидам. Была ГЛОБАЛЬНОЙ константой
# (ENGINE.LEAD_DM_PAUSE) — просьба 17.08 «сделай очередь по 15-30 сек» задела
# бы разгоном темпа ВСЕХ тенантов сразу, включая чужие конторы (Аркону), хотя
# просили только для одной. Сделано per-tenant по тому же образцу, что и cap.
DEFAULT_LEAD_DM_PAUSE = (30, 90)


async def get_lead_dm_pause(s: AsyncSession, tenant_id: int) -> tuple[int, int]:
    lo = await get_setting(s, f"lead_dm_pause_min:{tenant_id}", "")
    hi = await get_setting(s, f"lead_dm_pause_max:{tenant_id}", "")
    if lo.isdigit() and hi.isdigit() and int(hi) >= int(lo) > 0:
        return (int(lo), int(hi))
    return DEFAULT_LEAD_DM_PAUSE


async def set_lead_dm_pause(s: AsyncSession, tenant_id: int, lo: int, hi: int) -> None:
    lo, hi = max(1, int(lo)), max(1, int(hi))
    if hi < lo:
        lo, hi = hi, lo
    await set_setting(s, f"lead_dm_pause_min:{tenant_id}", str(lo))
    await set_setting(s, f"lead_dm_pause_max:{tenant_id}", str(hi))


async def get_lead_outreach_account_id(s: AsyncSession, tenant_id: int) -> int | None:
    """Какой MAX-аккаунт этого тенанта шлёт холодные офферы лидам. Нужен, только
    если у тенанта ПОДКЛЮЧЕНО НЕСКОЛЬКО MAX-номеров сразу (мультименеджерский
    кабинет) — тогда без явного выбора пайплайн брал бы «какой воркер первым
    попался» (порядок словаря в памяти, недетерминированно), и рассылка могла
    внезапно уйти с чужого номера вместо личного владельца (разбор 06.08 —
    именно так и вышло: ушло с номера менеджера Игоря вместо владельца).
    None означает «не выбрано явно» — вызывающий код сам решает, что делать
    (если MAX-аккаунт у тенанта ровно один — использует его без вопросов)."""
    raw = await get_setting(s, f"lead_outreach_account:{tenant_id}", "")
    return int(raw) if raw.isdigit() else None


async def set_lead_outreach_account_id(s: AsyncSession, tenant_id: int, account_id: int) -> None:
    await set_setting(s, f"lead_outreach_account:{tenant_id}", str(int(account_id)))


async def count_leads_contacted_today(s: AsyncSession, tenant_id: int) -> int:
    """Сколько лидов ЭТОГО тенанта реально получили оффер СЕГОДНЯ (по UTC-дате
    contacted_at). Просьба 06.08: раньше был простой флаг «сегодня уже
    запускали» — он выставлялся ДАЖЕ если все отправки провалились, и владелец
    жал /leads_send_now второй раз в тот же день, а пайплайн молча отказывал
    («уже отправляли»), хотя реально не ушло ни одного сообщения. Считаем по
    факту УСПЕШНЫХ отправок — так ручной повторный запуск честно досылает
    остаток дневного лимита, а не блокируется одним неудачным заходом."""
    today = dt.datetime.now(dt.timezone.utc).date()
    res = await s.execute(select(MaxLead.contacted_at).where(
        MaxLead.tenant_id == tenant_id, MaxLead.contacted_at.is_not(None)))
    return sum(1 for (ts,) in res.all() if _as_aware(ts) and _as_aware(ts).date() == today)


async def seed_default_categories(s: AsyncSession, tenant_id: int) -> int:
    """Добавить базовые категории спецтехники, пропуская уже существующие по имени.
    Возвращает число добавленных."""
    from app.engine.default_categories import DEFAULT_CATEGORIES
    existing = {c.name.strip().lower() for c in await list_categories(s, tenant_id)}
    added = 0
    for name, kws in DEFAULT_CATEGORIES:
        if name.strip().lower() in existing:
            continue
        s.add(Category(tenant_id=tenant_id, name=name,
                       keywords=[k.strip().lower() for k in kws if k.strip()]))
        added += 1
    await s.flush()
    return added


async def sync_default_keywords(s: AsyncSession, tenant_id: int) -> dict:
    """ДОБАВИТЬ недостающие ключевые слова в УЖЕ созданные категории.

    Зачем: `seed_default_categories` создаёт категорию ОДИН раз. Если позже мы
    дописали в справочник новое слово (реальный случай — «эп» для экскаватора-
    погрузчика), у существующих контор оно не появлялось: код обновился, а в БД
    осталось старьё, и клиент справедливо говорил «ЭП не добавил».

    Слова клиента НЕ трогаем и НЕ удаляем — только дополняем недостающими.
    Возвращает {категория: [добавленные слова]}."""
    from app.engine.default_categories import DEFAULT_CATEGORIES
    defaults = {n.strip().lower(): [k.strip().lower() for k in kws if k.strip()]
                for n, kws in DEFAULT_CATEGORIES}
    out: dict = {}
    for c in await list_categories(s, tenant_id):
        want = defaults.get((c.name or "").strip().lower())
        if not want:
            continue                      # своя категория клиента — не трогаем
        have = [str(k).strip().lower() for k in (c.keywords or [])]
        missing = [k for k in want if k not in have]
        if missing:
            c.keywords = have + missing   # присваиваем НОВЫЙ список: JSON-поле
            out[c.name] = missing         # иначе SQLAlchemy не заметит мутацию
    await s.flush()
    return out


async def bulk_add_categories(s: AsyncSession, tenant_id: int, lines: list[tuple[str, list[str]]]) -> int:
    """Добавить категории из разобранного списка (Название, [слова]), пропуская дубли."""
    existing = {c.name.strip().lower() for c in await list_categories(s, tenant_id)}
    added = 0
    for name, kws in lines:
        if not name or name.strip().lower() in existing:
            continue
        s.add(Category(tenant_id=tenant_id, name=name.strip(),
                       keywords=[k.strip().lower() for k in kws if k.strip()]))
        existing.add(name.strip().lower())
        added += 1
    await s.flush()
    return added


# ------------------------------- groups --------------------------------------
def group_cat_ids(g) -> set[int]:
    """Все типы техники чата: главный category_id + остальные из названия.

    extra_cats хранится JSON-строкой, а не отдельной таблицей: список короткий
    (2-3 id), меняется только вместе с названием чата, и связка через таблицу
    заставила бы каждый подбор групп делать лишний JOIN на каждую заявку."""
    out: set[int] = set()
    if getattr(g, "category_id", None) is not None:
        out.add(int(g.category_id))
    raw = getattr(g, "extra_cats", None)
    if raw:
        try:
            out.update(int(x) for x in json.loads(raw))
        except (ValueError, TypeError):
            # Битую строку молча игнорируем: потерять доп. категории не так страшно,
            # как уронить подбор групп для всей конторы на каждой заявке.
            pass
    return out


def _dump_extra(cat_ids, main: Optional[int]) -> Optional[str]:
    """Список категорий → JSON без главной (она уже в category_id)."""
    rest = [int(c) for c in (cat_ids or []) if main is None or int(c) != int(main)]
    return json.dumps(sorted(set(rest))) if rest else None


async def set_group_cats(s: AsyncSession, group_db_id: int, cat_ids: list[int],
                         tenant_id: Optional[int] = None) -> bool:
    """Переписать набор типов техники чата целиком (первый в списке — главный)."""
    g = await _own_group(s, group_db_id, tenant_id)
    if g is None:
        return False
    ids = [int(c) for c in (cat_ids or [])]
    g.category_id = ids[0] if ids else None
    g.extra_cats = _dump_extra(ids, g.category_id)
    return True


async def add_group(
    s: AsyncSession, tenant_id: int, platform: Platform, group_id: str, title: str = "",
    account_id: Optional[int] = None, category_id: Optional[int] = None, is_free_tech: bool = False,
    is_universal: bool = False, is_blacklist: bool = False, is_crew: bool = False,
    extra_cats: Optional[list[int]] = None,
) -> DestGroup:
    """GET-OR-CREATE получателя.

    Раньше это был безусловный INSERT: повторный импорт/ручное добавление плодили
    дубли одной группы, заявка уходила в неё несколько раз, а «убрать» из кабинета
    удаляло лишь одну из строк — чат оставался в рассылке.
    """
    res = await s.execute(
        select(DestGroup).where(
            DestGroup.tenant_id == tenant_id,
            DestGroup.platform == platform,
            DestGroup.group_id == str(group_id),
            DestGroup.account_id == account_id,
        )
    )
    g = res.scalars().first()
    if g is not None:
        if title:
            g.title = title
        if category_id is not None:
            g.category_id = category_id
        if extra_cats:
            # Дополняем, а не затираем: у существующей строки могла быть ручная
            # правка категории, и терять её из-за повторного импорта нельзя.
            merged = sorted(set(json.loads(g.extra_cats or "[]")) | set(extra_cats))
            g.extra_cats = _dump_extra(merged, g.category_id)
        if is_free_tech:
            g.is_free_tech = True
        if is_universal:
            g.is_universal = True
        if is_blacklist:
            g.is_blacklist = True
        if is_crew:
            g.is_crew = True
        return g
    g = DestGroup(
        tenant_id=tenant_id, platform=platform, group_id=str(group_id), title=title,
        account_id=account_id, category_id=category_id, is_free_tech=is_free_tech,
        is_universal=is_universal, is_blacklist=is_blacklist, is_crew=is_crew,
        extra_cats=_dump_extra(extra_cats, category_id),
    )
    s.add(g)
    await s.flush()
    return g


async def list_groups(s: AsyncSession, tenant_id: int, platform: Optional[Platform] = None) -> list[DestGroup]:
    q = select(DestGroup).where(DestGroup.tenant_id == tenant_id).order_by(DestGroup.id)
    if platform:
        q = q.where(DestGroup.platform == platform)
    res = await s.execute(q)
    return list(res.scalars().all())


async def get_group(s: AsyncSession, group_db_id: int) -> Optional[DestGroup]:
    return await s.get(DestGroup, group_db_id)


# Сколько неудач ПОДРЯД до авто-отключения группы-получателя.
FAIL_STREAK_LIMIT = 5


async def mark_send_results(s: AsyncSession, tenant_id: int, platform: Platform,
                            failed_ids: set[str], sent_ids: set[str],
                            account_id: Optional[int] = None) -> list[str]:
    """Обновить здоровье получателей после рассылки.

    Успех — сбрасывает счётчик; неудача — увеличивает. При FAIL_STREAK_LIMIT неудач
    подряд группа отключается (disabled=True), чтобы не долбиться в мёртвый чат
    (TOPIC_CLOSED, кик, нет прав). Возвращает названия отключённых групп.
    """
    if not failed_ids and not sent_ids:
        return []
    conds = [
        DestGroup.tenant_id == tenant_id,
        DestGroup.platform == platform,
        DestGroup.group_id.in_(list(failed_ids | sent_ids)),
    ]
    # Считаем здоровье ПО КОНКРЕТНОМУ аккаунту: одна и та же группа может быть у
    # нескольких аккаунтов, и провал у одного (кикнули именно его) не должен
    # отключать её у остальных, которые шлют туда успешно.
    if account_id is not None:
        conds.append(DestGroup.account_id == account_id)
    res = await s.execute(select(DestGroup).where(*conds))
    just_disabled: list[str] = []
    for g in res.scalars().all():
        if g.group_id in failed_ids:
            g.fail_streak = (g.fail_streak or 0) + 1
            if g.fail_streak >= FAIL_STREAK_LIMIT and not g.disabled:
                g.disabled = True
                just_disabled.append(g.title or g.group_id)
        else:
            if g.fail_streak:
                g.fail_streak = 0
    return just_disabled


async def _own_group(s: AsyncSession, group_db_id: int, tenant_id: Optional[int]):
    """Достать группу, УБЕДИВШИСЬ, что она принадлежит этому тенанту.

    Защита от IDOR: id группы приходит из callback_data кнопки, его можно подделать.
    Без этой проверки владелец одной конторы мог править/удалять получателей чужой.
    """
    g = await s.get(DestGroup, group_db_id)
    if not g:
        return None
    if tenant_id is not None and g.tenant_id != tenant_id:
        return None
    return g


async def enable_group(s: AsyncSession, group_db_id: int, tenant_id: Optional[int] = None) -> bool:
    """Вернуть отключённую группу в рассылку (сбросив счётчик неудач).

    role_locked обязателен: без него суточная перепроверка названий (recheck_groups)
    снова отключала чат, если фильтр считает его «drop» — человек возвращал группу,
    а к утру она опять пропадала. Явное «верни в рассылку» сильнее догадки по имени.
    """
    g = await _own_group(s, group_db_id, tenant_id)
    if not g:
        return False
    g.disabled = False
    g.fail_streak = 0
    g.role_locked = True
    return True


async def remove_group(s: AsyncSession, group_db_id: int, tenant_id: Optional[int] = None) -> bool:
    """Убрать группу из получателей (напр. ложное срабатывание авто-фильтра).

    МЯГКОЕ удаление: строку сохраняем и помечаем disabled. Раньше строка удалялась
    физически, и следующий авто-подбор возвращал убранный клиентом чат обратно в
    рассылку — клиент выключал одно и то же по кругу. Теперь запись остаётся, импорт
    видит её как уже известную и не добавляет заново, а рассылка её пропускает.
    """
    g = await _own_group(s, group_db_id, tenant_id)
    if not g:
        return False
    g.disabled = True
    g.fail_streak = 0
    return True


async def group_ids_set(s: AsyncSession, tenant_id: int, platform: Platform) -> set[str]:
    """Множество group_id уже добавленных получателей платформы (для «добавить пропущенные»)."""
    return {g.group_id for g in await list_groups(s, tenant_id, platform)}


async def set_group_category(s: AsyncSession, group_db_id: int, category_id: Optional[int],
                             tenant_id: Optional[int] = None) -> None:
    g = await _own_group(s, group_db_id, tenant_id)
    if g:
        g.category_id = category_id


async def toggle_group_category(s: AsyncSession, group_db_id: int, category_id: int,
                                tenant_id: Optional[int] = None) -> bool:
    """Переключить принадлежность группы к категории. True — теперь привязана.

    Ставит role_locked: привязку сделал человек в «Привязать группы к категориям»,
    и суточная перепроверка по названию не вправе её переигрывать (recheck_groups
    иначе переприсваивал category_id по своему вердикту, и снятая галочка
    возвращалась к утру сама).
    """
    g = await _own_group(s, group_db_id, tenant_id)
    if not g:
        return False
    g.role_locked = True
    # Ручная привязка ТОЧНАЯ: авто-подобранные из названия доп. типы убираем.
    # Иначе человек снимает «Автокран» с чата «Краны Вышки Манипуляторы», а тот
    # продолжает получать краны — из extra_cats, невидимо для него.
    g.extra_cats = None
    if g.category_id == category_id:
        g.category_id = None
        return False
    g.category_id = category_id
    return True


async def toggle_group_free(s: AsyncSession, group_db_id: int,
                            tenant_id: Optional[int] = None) -> bool:
    """Пометить чат как «свободная техника» (получает только #свободно).

    Роли взаимоисключающие: включая free, гасим crew/ЧС. Иначе чат мог остаться
    одновременно crew и free, а в routing.select_groups crew отбирается РАНЬШЕ
    free — на экране стояла галочка 🆓, а #свободно туда не приходило никогда.
    """
    g = await _own_group(s, group_db_id, tenant_id)
    if not g:
        return False
    g.is_free_tech = not g.is_free_tech
    if g.is_free_tech:
        g.is_crew = g.is_blacklist = g.is_universal = False
    g.role_locked = True
    return g.is_free_tech


# Роли получателя, взаимоисключающие: определяют, ЧТО чат вообще получает.
# Ключ роли → (is_crew, is_blacklist, is_free_tech)
GROUP_ROLES: dict[str, tuple[bool, bool, bool]] = {
    "normal": (False, False, False),   # обычный: заявки по категории + общий пул
    "crew":   (True,  False, False),   # чат людей (машинисты/водители): только #машинист
    "chs":    (False, True,  False),   # ЧС/пробивка контрагентов: только #чс
    "free":   (False, False, True),    # «свободная техника»: только #свободно
}


def group_role(g: DestGroup) -> str:
    """Текущая роль получателя (обратное к set_group_role)."""
    if g.is_crew:
        return "crew"
    if g.is_blacklist:
        return "chs"
    if g.is_free_tech:
        return "free"
    return "normal"


async def set_group_role(s: AsyncSession, group_db_id: int, role: str,
                         tenant_id: Optional[int] = None) -> bool:
    """РУЧНАЯ установка роли чата владельцем. Ставит role_locked, чтобы суточная
    перепроверка по названию больше не переигрывала решение человека.

    Ради этого и делалось: внутренний чат «Экипаж» называется как угодно, авто-фильтр
    его не опознаёт и шлёт туда заявки на технику. Теперь владелец помечает его сам.
    """
    if role not in GROUP_ROLES:
        return False
    g = await _own_group(s, group_db_id, tenant_id)
    if not g:
        return False
    g.is_crew, g.is_blacklist, g.is_free_tech = GROUP_ROLES[role]
    if role != "normal":
        # спец-пул не может быть одновременно «универсальным» (тот получает ВСЁ)
        g.is_universal = False
    g.role_locked = True
    # Роль назначили осознанно — значит чат нужен в рассылке (иначе его убирают
    # кнопкой «убрать»). Снимаем авто-отключение, иначе выбор не даст эффекта.
    g.disabled = False
    g.fail_streak = 0
    return True


async def toggle_group_universal(s: AsyncSession, group_db_id: int,
                                 tenant_id: Optional[int] = None) -> bool:
    """Универсальный чат («Спецтехника Москва») получает КАЖДУЮ заявку сверх
    профильных. Доп. признак, категорию не отменяет. True — теперь универсальный."""
    g = await _own_group(s, group_db_id, tenant_id)
    if not g:
        return False
    if g.is_crew or g.is_blacklist or g.is_free_tech:
        return False        # спец-пул универсальным быть не может
    g.is_universal = not g.is_universal
    g.role_locked = True
    return g.is_universal


async def count_groups_in_category(s: AsyncSession, tenant_id: int, category_id: int) -> int:
    """Сколько чатов получают заявки этой категории.

    Считаем и по доп. типам из названия: чат «ТРАЛЫ ШАЛАНДЫ» получает и шаланды
    тоже, и владелец должен видеть его в счётчике обеих категорий — иначе цифра
    рядом с категорией занижена и выглядит как «сюда слать некуда»."""
    res = await s.execute(select(DestGroup).where(DestGroup.tenant_id == tenant_id))
    return sum(1 for g in res.scalars().all() if int(category_id) in group_cat_ids(g))


# ------------------------------- payments ------------------------------------
async def add_payment(s: AsyncSession, tenant_id: int, amount_rub: int, external_id: str = "", provider: str = "yookassa") -> Payment:
    p = Payment(tenant_id=tenant_id, amount_rub=amount_rub, external_id=external_id, provider=provider)
    s.add(p)
    await s.flush()
    return p


async def get_payment_by_external(s: AsyncSession, external_id: str) -> Optional[Payment]:
    res = await s.execute(select(Payment).where(Payment.external_id == str(external_id)))
    return res.scalars().first()


async def set_payment_status(s: AsyncSession, external_id: str, status: str) -> bool:
    """Отметить статус платежа. Возвращает True, если статус ИЗМЕНИЛСЯ на succeeded
    именно сейчас — чтобы подписку продлили РОВНО ОДИН раз (защита от двойного
    зачисления, если опрос и повторный запуск сработают одновременно)."""
    p = await get_payment_by_external(s, external_id)
    if not p:
        return False
    was_paid = (p.status == "succeeded")
    p.status = status
    return (status == "succeeded") and not was_paid


async def pending_payments(s: AsyncSession) -> list[Payment]:
    """Неоконченные платежи — их надо дослеживать после перезапуска процесса."""
    res = await s.execute(
        select(Payment).where(Payment.status.in_(["pending", "waiting_for_capture"]))
    )
    return list(res.scalars().all())


# ---------------------- активность групп (приоритет живых) --------------------
async def bump_activity(s: AsyncSession, tenant_id: int, platform: Platform,
                        counts: dict[str, int], day: Optional[dt.date] = None) -> None:
    """Прибавить счётчики сообщений по чатам за сутки (counts: {chat_id: n})."""
    if not counts:
        return
    day = day or dt.date.today()
    res = await s.execute(
        select(GroupActivity).where(
            GroupActivity.tenant_id == tenant_id,
            GroupActivity.platform == platform,
            GroupActivity.day == day,
            GroupActivity.chat_id.in_(list(counts.keys())),
        )
    )
    existing = {row.chat_id: row for row in res.scalars().all()}
    for chat_id, n in counts.items():
        if not n:
            continue
        row = existing.get(str(chat_id))
        if row:
            row.msg_count = (row.msg_count or 0) + int(n)
        else:
            s.add(GroupActivity(tenant_id=tenant_id, platform=platform,
                                chat_id=str(chat_id), day=day, msg_count=int(n)))


async def activity_map(s: AsyncSession, tenant_id: int, platform: Platform,
                       days: int = 7) -> dict[str, float]:
    """{chat_id: среднее число сообщений в сутки} за последние `days` дней.

    Среднее (а не сумма) — чтобы порог «50 сообщений в день» не зависел от того,
    сколько дней система уже наблюдает.

    Знаменатель — число ПОЛНЫХ наблюдавшихся суток плюс ДОЛЯ уже прошедшего
    сегодняшнего дня. Раньше сегодня считался за целые сутки, и активность резко
    занижалась: если наблюдений два дня, а сейчас полдень, чат со 100 сообщениями
    за сегодня получал 50/сутки вместо честных 66 — и не проходил порог живых.
    """
    today = dt.date.today()
    since = today - dt.timedelta(days=days - 1)
    res = await s.execute(
        select(GroupActivity).where(
            GroupActivity.tenant_id == tenant_id,
            GroupActivity.platform == platform,
            GroupActivity.day >= since,
        )
    )
    rows = list(res.scalars().all())
    if not rows:
        return {}
    observed = {r.day for r in rows}
    full_days = len(observed - {today})
    if today in observed:
        now = dt.datetime.now()
        # Доля суток; не меньше четверти, иначе сразу после полуночи одно сообщение
        # выглядело бы как сотни в день.
        elapsed = (now - dt.datetime.combine(today, dt.time.min)).total_seconds() / 86400
        full_days += max(0.25, min(1.0, elapsed))
    denom = full_days or 1.0
    totals: dict[str, int] = {}
    for r in rows:
        totals[r.chat_id] = totals.get(r.chat_id, 0) + int(r.msg_count or 0)
    return {cid: total / denom for cid, total in totals.items()}


async def set_activity_day(s: AsyncSession, tenant_id: int, platform: Platform,
                           counts: dict[str, int], day: dt.date) -> None:
    """ЗАМЕНИТЬ счётчики за конкретные сутки (в отличие от bump_activity, который
    прибавляет). Нужно для перечитывания истории чатов: повторный проход не должен
    удваивать статистику, а обновлённые данные должны вытеснять старые.
    """
    if not counts:
        return
    res = await s.execute(
        select(GroupActivity).where(
            GroupActivity.tenant_id == tenant_id,
            GroupActivity.platform == platform,
            GroupActivity.day == day,
            GroupActivity.chat_id.in_([str(c) for c in counts.keys()]),
        )
    )
    existing = {row.chat_id: row for row in res.scalars().all()}
    for chat_id, n in counts.items():
        row = existing.get(str(chat_id))
        if row:
            row.msg_count = int(n)
        else:
            s.add(GroupActivity(tenant_id=tenant_id, platform=platform,
                                chat_id=str(chat_id), day=day, msg_count=int(n)))


async def cleanup_activity(s: AsyncSession, keep_days: int = 30) -> int:
    """Удалить старые дневные срезы активности. Возвращает число удалённых строк."""
    cutoff = dt.date.today() - dt.timedelta(days=keep_days)
    res = await s.execute(delete(GroupActivity).where(GroupActivity.day < cutoff))
    return res.rowcount or 0


async def get_activity_settings(s: AsyncSession, tenant_id: int) -> dict:
    """Настройки приоритета по активности: вкл/выкл и пороги «живой» группы."""
    from app.engine.routing import DEFAULT_LADDER, parse_ladder
    t = await s.get(Tenant, tenant_id)
    if not t:
        return {"enabled": True, "active_min_profile": 50, "active_min_common": 100,
                "dead_max_per_day": 0, "ladder": list(DEFAULT_LADDER)}
    return {
        "enabled": bool(t.activity_enabled) if t.activity_enabled is not None else True,
        "active_min_profile": int(t.active_min_profile if t.active_min_profile is not None else 50),
        "active_min_common": int(t.active_min_common if t.active_min_common is not None else 100),
        "dead_max_per_day": int(t.dead_max_per_day if t.dead_max_per_day is not None else 0),
        # Пустая строка = лестница выключена (старое поведение: профильные раньше общих).
        "ladder": (parse_ladder(t.activity_ladder)
                   if (t.activity_ladder or "").strip() else []),
    }


async def set_activity_settings(s: AsyncSession, tenant_id: int, *, enabled: Optional[bool] = None,
                                active_min_profile: Optional[int] = None,
                                active_min_common: Optional[int] = None,
                                dead_max_per_day: Optional[int] = None,
                                ladder: Optional[str] = None) -> None:
    t = await s.get(Tenant, tenant_id)
    if not t:
        return
    if ladder is not None:
        from app.engine.routing import parse_ladder
        raw = str(ladder).strip()
        # Пустая строка — осознанное «выключить лестницу», её и сохраняем как есть.
        t.activity_ladder = ("" if not raw
                             else ",".join(f"{v:g}" for v in parse_ladder(raw)))
    if enabled is not None:
        t.activity_enabled = bool(enabled)
    if active_min_profile is not None:
        t.active_min_profile = max(0, int(active_min_profile))
    if active_min_common is not None:
        t.active_min_common = max(0, int(active_min_common))
    if dead_max_per_day is not None:
        t.dead_max_per_day = max(0, int(dead_max_per_day))


# --------------------------- команда кабинета -------------------------------
async def ensure_owner_member(s: AsyncSession, tenant_id: int, owner_tg_id: int,
                              display_name: str = "") -> None:
    """Гарантировать, что владелец числится в команде с ролью owner.

    Владелец есть у каждого тенанта через tenants.owner_tg_id, но старые тенанты,
    созданные до появления TenantMember, могут не иметь строки в этой таблице.
    Функция вызывается при первом заходе владельца в кабинет — идемпотентна.
    """
    res = await s.execute(select(TenantMember).where(
        TenantMember.tenant_id == tenant_id,
        TenantMember.tg_id == owner_tg_id))
    if res.scalar_one_or_none():
        return
    s.add(TenantMember(tenant_id=tenant_id, tg_id=owner_tg_id,
                       display_name=display_name, role="owner"))


async def team_seats_left(s: AsyncSession, tenant_id: int) -> int:
    """Сколько мест в команде ещё свободно (тариф — до TEAM_LIMIT человек, считая владельца)."""
    res = await s.execute(select(func.count()).select_from(TenantMember)
                          .where(TenantMember.tenant_id == tenant_id))
    return max(0, config.TEAM_LIMIT - int(res.scalar() or 0))


async def add_member(s: AsyncSession, tenant_id: int, tg_id: int,
                     display_name: str = "") -> bool:
    """Добавить сотрудника. True — новый, False — уже был в команде (идемпотентно).

    ЛИМИТ ТАРИФА: в конторе не больше config.TEAM_LIMIT человек ВМЕСТЕ с владельцем.
    Проверка именно здесь (а не только в UI) — чтобы лимит нельзя было обойти
    старой ссылкой-приглашением, которую переслали лишним людям."""
    res = await s.execute(select(TenantMember).where(
        TenantMember.tenant_id == tenant_id,
        TenantMember.tg_id == int(tg_id)))
    row = res.scalar_one_or_none()
    if row:
        # На случай, когда сотрудник заходит повторно и сменил имя — обновляем.
        if display_name and row.display_name != display_name:
            row.display_name = display_name[:120]
        return False
    if await team_seats_left(s, tenant_id) <= 0:
        raise TeamFull(f"в команде уже {config.TEAM_LIMIT} человек")
    s.add(TenantMember(tenant_id=tenant_id, tg_id=int(tg_id),
                       display_name=display_name[:120], role="member"))
    return True


async def remove_member(s: AsyncSession, tenant_id: int, tg_id: int) -> bool:
    """Удалить сотрудника. Владельца удалить нельзя — вернём False."""
    res = await s.execute(select(TenantMember).where(
        TenantMember.tenant_id == tenant_id,
        TenantMember.tg_id == int(tg_id)))
    row = res.scalar_one_or_none()
    if row is None or row.role == "owner":
        return False
    await s.delete(row)
    return True


async def transfer_ownership(s: AsyncSession, tenant_id: int, from_tg_id: int,
                             to_tg_id: int) -> bool:
    """Передать владение кабинетом другому члену команды (просьба 04.08).

    Новый владелец ОБЯЗАН уже быть в команде (зашёл по ссылке-приглашению) —
    передавать права постороннему нельзя, иначе можно случайно/по ошибке отдать
    контору не тому tg_id. from_tg_id сверяем с ТЕКУЩИМ владельцем на момент
    вызова — защита от гонки (два таба «Передать владение» одновременно).
    Прежний владелец остаётся в команде обычным сотрудником (роль member), а не
    выкидывается — чтобы не потерять доступ к своим же подключённым аккаунтам."""
    t = await s.get(Tenant, tenant_id)
    if t is None or int(t.owner_tg_id) != int(from_tg_id):
        return False
    if int(from_tg_id) == int(to_tg_id):
        return True   # «передать себе же» — уже владелец, менять нечего (no-op,
        # НЕ падать в код ниже: from/to указывали бы на ОДНУ И ТУ ЖЕ строку
        # TenantMember, и второе присваивание роли молча стирало бы первое)
    res = await s.execute(select(TenantMember).where(
        TenantMember.tenant_id == tenant_id, TenantMember.tg_id == int(to_tg_id)))
    new_owner_row = res.scalar_one_or_none()
    if new_owner_row is None:
        return False   # новый владелец должен УЖЕ быть в команде
    res2 = await s.execute(select(TenantMember).where(
        TenantMember.tenant_id == tenant_id, TenantMember.tg_id == int(from_tg_id)))
    old_owner_row = res2.scalar_one_or_none()
    t.owner_tg_id = int(to_tg_id)
    new_owner_row.role = "owner"
    if old_owner_row is not None:
        old_owner_row.role = "member"
    return True


async def list_members(s: AsyncSession, tenant_id: int) -> list[TenantMember]:
    """Команда тенанта — владелец первым, дальше по порядку добавления."""
    res = await s.execute(select(TenantMember)
                          .where(TenantMember.tenant_id == tenant_id)
                          .order_by(TenantMember.role != "owner", TenantMember.added_at))
    return list(res.scalars().all())


async def is_team_member(s: AsyncSession, tenant_id: int, tg_id: int) -> bool:
    """Есть ли у пользователя доступ к кабинету (владелец или приглашённый)."""
    res = await s.execute(select(TenantMember.id).where(
        TenantMember.tenant_id == tenant_id,
        TenantMember.tg_id == int(tg_id)))
    return res.scalar_one_or_none() is not None


async def find_tenant_for_user(s: AsyncSession, tg_id: int) -> Optional[Tenant]:
    """Кабинет, в который входит пользователь как член команды (любая роль).

    Нужно для сотрудника: он не оплачивал — get_tenant_by_owner его не найдёт,
    поэтому онбординг главного бота должен уметь распознать «уже в чужой команде»
    и не предлагать «оформить подключение».
    """
    res = await s.execute(select(Tenant).join(
        TenantMember, TenantMember.tenant_id == Tenant.id)
        .where(TenantMember.tg_id == int(tg_id))
        .order_by(TenantMember.role != "owner"))
    return res.scalars().first()


# ------------------------- пригласительные ссылки --------------------------
async def create_team_invite(s: AsyncSession, tenant_id: int,
                             created_by_tg_id: int) -> str:
    """Постоянная ссылка-приглашение в команду. Ссылка соберётся в кабинете.

    Просьба 04.08: раньше токен был одноразовым (сработал у первого перешедшего
    и всё) — при нескольких сотрудниках владелец плодил ссылку на каждого, а
    ушедший сотрудник не мог вернуться по старой ссылке. Теперь это ПОСТОЯННАЯ
    ссылка компании: по ней может зайти любой (до лимита мест), можно выйти и
    зайти обратно той же ссылкой — живёт, пока владелец её явно не отзовёт."""
    import secrets
    token = "t" + secrets.token_urlsafe(18)
    s.add(TeamInvite(token=token, tenant_id=tenant_id,
                     created_by_tg_id=int(created_by_tg_id)))
    return token


async def get_or_create_team_invite(s: AsyncSession, tenant_id: int,
                                    created_by_tg_id: int) -> str:
    """Постоянная ссылка компании: переиспользуем уже действующую (не отозванную),
    чтобы «Пригласить сотрудника» не плодило второй, третий... токен на одну и ту
    же контору — один стандартный линк, которым делятся с любым числом людей."""
    res = await s.execute(select(TeamInvite.token)
                          .where(TeamInvite.tenant_id == tenant_id,
                                 TeamInvite.revoked == False)  # noqa: E712
                          .order_by(TeamInvite.created_at.desc()).limit(1))
    token = res.scalar_one_or_none()
    if token:
        return token
    return await create_team_invite(s, tenant_id, created_by_tg_id)


async def consume_team_invite(s: AsyncSession, token: str, tg_id: int) -> Optional[int]:
    """Использовать инвайт: возвращает tenant_id или None (нет / отозван).

    Ссылка ПОСТОЯННАЯ (просьба 04.08) — намеренно НЕ одноразовая: по ней может
    зайти любой человек (лимит мест по-прежнему проверяет add_member), а вышедший
    из команды сотрудник может вернуться этой же ссылкой. used_by_tg_id/used_at
    теперь означают «кто/когда воспользовался последним», не блокировку повтора."""
    res = await s.execute(select(TeamInvite).where(TeamInvite.token == token))
    inv = res.scalar_one_or_none()
    if inv is None or inv.revoked:
        return None
    inv.used_by_tg_id = int(tg_id)
    inv.used_at = dt.datetime.now(dt.timezone.utc)
    return inv.tenant_id


async def revoke_team_invite(s: AsyncSession, token: str, tenant_id: int) -> bool:
    """Отозвать ссылку (владелец передумал / ссылка утекла). Ссылка постоянная,
    поэтому в отличие от старой одноразовой версии её можно отозвать в ЛЮБОЙ
    момент — даже если ей уже кто-то пользовался, отзыв просто перестаёт пускать
    по ней НОВЫХ людей, уже вошедших это не выкидывает."""
    res = await s.execute(select(TeamInvite).where(
        TeamInvite.token == token,
        TeamInvite.tenant_id == tenant_id))
    inv = res.scalar_one_or_none()
    if inv is None:
        return False
    inv.revoked = True
    return True


async def list_open_invites(s: AsyncSession, tenant_id: int) -> list[TeamInvite]:
    """Живые (не отозванные) постоянные ссылки-приглашения тенанта — рабочие,
    даже если ими уже кто-то воспользовался (ссылка не одноразовая)."""
    res = await s.execute(select(TeamInvite)
                          .where(TeamInvite.tenant_id == tenant_id,
                                 TeamInvite.revoked == False)  # noqa: E712
                          .order_by(TeamInvite.created_at.desc()))
    return list(res.scalars().all())


# ----------------------- глобальные настройки сервиса -----------------------
# Значения по умолчанию для рекламной подписи под каждой заявкой. Подпись
# рекламирует наш сервис в чужих чатах спецтехники — источник новых клиентов.
DEFAULT_PROMO_TEXT = "— — —\n📣 Рассылка заявок по спецтехнике: {bot}"


async def get_setting(s: AsyncSession, key: str, default: str = "") -> str:
    row = await s.get(AppSetting, key)
    return row.value if row is not None else default


async def set_setting(s: AsyncSession, key: str, value: str) -> None:
    row = await s.get(AppSetting, key)
    if row is None:
        s.add(AppSetting(key=key, value=value))
    else:
        row.value = value


async def get_promo(s: AsyncSession) -> dict:
    """Настройки рекламной подписи: включена ли и какой текст."""
    enabled = (await get_setting(s, "promo_enabled", "0")) == "1"
    text = await get_setting(s, "promo_text", "") or DEFAULT_PROMO_TEXT
    return {"enabled": enabled, "text": text}


async def set_promo_enabled(s: AsyncSession, enabled: bool) -> None:
    await set_setting(s, "promo_enabled", "1" if enabled else "0")


async def set_promo_text(s: AsyncSession, text: str) -> None:
    await set_setting(s, "promo_text", text.strip()[:400])


async def promo_footer_for(s: AsyncSession, tenant_id: int, bot_at: str = "") -> str:
    """Подпись, которую надо добавить под заявки ЭТОЙ конторы. "" — не добавлять.

    Подпись уходит в чужие чаты под текстом клиента, поэтому включается не
    всем подряд:
      • выключена глобально в админ-панели → никому;
      • контора освобождена (promo_exempt) → без подписи;
      • контора платит (есть успешный платёж) → без подписи, и флаг ставится
        сам, чтобы не проверять историю платежей на каждой заявке.

    Смысл: бесплатное пользование оплачивается упоминанием, платное — деньгами.
    Это же аргумент к переходу на платный тариф, а не только канал привлечения.
    """
    promo = await get_promo(s)
    if not promo.get("enabled") or not promo.get("text"):
        return ""
    t = await s.get(Tenant, tenant_id)
    if t is None:
        return ""
    if getattr(t, "promo_exempt", False):
        return ""
    paid = await s.execute(select(Payment).where(
        Payment.tenant_id == tenant_id, Payment.status == "succeeded"))
    if paid.scalars().first() is not None:
        t.promo_exempt = True          # заплатил — больше не спрашиваем
        return ""
    return promo["text"].replace("{bot}", bot_at or "").strip()


async def set_promo_exempt(s: AsyncSession, tenant_id: int, exempt: bool) -> bool:
    """Руками освободить контору от подписи (или вернуть)."""
    t = await s.get(Tenant, tenant_id)
    if t is None:
        return False
    t.promo_exempt = bool(exempt)
    return True


# --------------------------- реферальная программа --------------------------
REFERRAL_PERCENT = 30  # процент рефереру от суммы платежа приведённого клиента

# ─────────────── напоминание о реферальной программе ────────────────────────
# Программа работает, но о ней знают только те, кто сам залез в меню. Напоминаем
# ОДИН раз и в правильный момент: когда человек уже неделю пользуется сервисом и
# видел его пользу своими глазами — тогда рекомендация даётся легко. Раньше — это
# просьба к незнакомцу, позже — про нас уже забыли.
# 0 дней = выключено (сейчас так и есть).
REFERRAL_NUDGE_KEY = "referral_nudge_days"


async def get_referral_nudge_days(s: AsyncSession) -> int:
    try:
        return int(await get_setting(s, REFERRAL_NUDGE_KEY, "0") or 0)
    except ValueError:
        return 0


async def set_referral_nudge_days(s: AsyncSession, days: int) -> None:
    await set_setting(s, REFERRAL_NUDGE_KEY, str(max(0, int(days))))


async def referral_nudge_sent(s: AsyncSession, tenant_id: int) -> bool:
    return (await get_setting(s, f"referral_nudge_done:{tenant_id}", "0")) == "1"


async def mark_referral_nudge_sent(s: AsyncSession, tenant_id: int) -> None:
    await set_setting(s, f"referral_nudge_done:{tenant_id}", "1")


async def tenants_due_referral_nudge(s: AsyncSession, days: int) -> list[Tenant]:
    """Кому пора рассказать про реферальную программу.

    Условия: бот работает не меньше `days` дней, контора реально пользуется
    сервисом (были заявки), и напоминание ещё не отправляли. Молчунам не пишем —
    предлагать «порекомендуйте нас» тому, кто ни разу ничего не разослал, значит
    получить обратное впечатление.
    """
    if days <= 0:
        return []
    edge = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    res = await s.execute(select(Tenant))
    out = []
    for t in res.scalars().all():
        if not t.client_bot_username:
            continue
        born = _as_aware(getattr(t, "bot_created_at", None) or t.created_at)
        if born is None or born > edge:
            continue
        if await referral_nudge_sent(s, t.id):
            continue
        stats = await manager_stats(s, t.id, days=days)
        if not stats or sum(r["total"] for r in stats) <= 0:
            continue                     # молчунам не предлагаем
        out.append(t)
    return out


async def set_pending_referral(s: AsyncSession, referred_tg_id: int,
                               referrer_tenant_id: int) -> bool:
    """Запомнить, что этого пользователя привёл referrer_tenant_id (до создания его
    тенанта). Возвращает False, если пользователь уже с рефером или это самоприглашение
    (нельзя привести самого себя)."""
    referrer = await s.get(Tenant, referrer_tenant_id)
    if referrer is None:
        return False
    # уже есть тенант у этого tg — поздно, реферала не назначаем
    existing = await get_tenant_by_owner(s, referred_tg_id)
    if existing is not None:
        return False
    if referrer.owner_tg_id == referred_tg_id:
        return False  # сам себя пригласить нельзя
    row = await s.get(PendingReferral, referred_tg_id)
    if row is None:
        s.add(PendingReferral(referred_tg_id=referred_tg_id,
                              referrer_tenant_id=referrer_tenant_id))
    else:
        row.referrer_tenant_id = referrer_tenant_id
    return True


async def apply_pending_referral(s: AsyncSession, tenant_id: int, owner_tg_id: int) -> None:
    """При создании тенанта перенести отложенного реферера в Tenant.referred_by."""
    row = await s.get(PendingReferral, owner_tg_id)
    if row is None:
        return
    t = await s.get(Tenant, tenant_id)
    # защита от петли: реферер не может быть самим этим тенантом
    if t is not None and row.referrer_tenant_id != tenant_id and t.referred_by_tenant_id is None:
        t.referred_by_tenant_id = row.referrer_tenant_id
    await s.delete(row)


async def accrue_referral(s: AsyncSession, referred_tenant_id: int,
                          payment_external_id: str, payment_amount_rub: int) -> Optional[int]:
    """Начислить рефереру 30% за оплату приведённого клиента. Идемпотентно по
    payment_external_id. Возвращает сумму начисления или None (нет реферера/дубль)."""
    t = await s.get(Tenant, referred_tenant_id)
    if t is None or not t.referred_by_tenant_id:
        return None
    # уже начисляли за этот платёж?
    dup = await s.execute(select(ReferralEarning).where(
        ReferralEarning.payment_external_id == payment_external_id))
    if dup.scalar_one_or_none() is not None:
        return None
    amount = int(payment_amount_rub) * REFERRAL_PERCENT // 100
    s.add(ReferralEarning(
        referrer_tenant_id=t.referred_by_tenant_id,
        referred_tenant_id=referred_tenant_id,
        payment_external_id=payment_external_id,
        amount_rub=amount))
    return amount


async def referral_stats(s: AsyncSession, tenant_id: int) -> dict:
    """Статистика реферера: сколько привёл, сколько заработал, сколько к выплате."""
    referred = await s.execute(select(Tenant.id).where(
        Tenant.referred_by_tenant_id == tenant_id))
    referred_ids = [r for r in referred.scalars().all()]
    earns = await s.execute(select(ReferralEarning).where(
        ReferralEarning.referrer_tenant_id == tenant_id))
    rows = list(earns.scalars().all())
    total = sum(r.amount_rub for r in rows)
    unpaid = sum(r.amount_rub for r in rows if not r.paid_out)
    return {
        "referred_count": len(referred_ids),
        "paid_conversions": len(rows),
        "total_rub": total,
        "unpaid_rub": unpaid,
    }


async def all_referral_earnings(s: AsyncSession, only_unpaid: bool = True) -> list[ReferralEarning]:
    """Для админа: все начисления (по умолчанию неоплаченные) — кому и сколько платить."""
    q = select(ReferralEarning).order_by(ReferralEarning.created_at)
    if only_unpaid:
        q = q.where(ReferralEarning.paid_out == False)  # noqa: E712
    res = await s.execute(q)
    return list(res.scalars().all())


# ------------------------- аналитика заявок (статистика) --------------------
# Слова, которыми диспетчер помечает заявку закрытой (правкой сообщения-источника).
CLOSED_MARKERS = ("закрыт", "закрыто", "готов", "отработан", "выполнен", "сделан",
                  "нашёл", "нашел", "найдено", "✅", "✔")


def looks_closed(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in CLOSED_MARKERS)


async def record_request(s: AsyncSession, tenant_id: int, manager_tg_id, source_account_id,
                         source_chat_id: str, message_id: str, kind: str,
                         categories: str, groups_planned: int) -> Optional[RequestStat]:
    """Записать пойманную заявку (идемпотентно по message). Возврат — строка или None
    (если такая заявка уже учтена)."""
    dup = await s.execute(select(RequestStat).where(
        RequestStat.tenant_id == tenant_id,
        RequestStat.source_chat_id == str(source_chat_id),
        RequestStat.message_id == str(message_id)))
    if dup.scalar_one_or_none() is not None:
        return None
    row = RequestStat(
        tenant_id=tenant_id, manager_tg_id=manager_tg_id,
        source_account_id=source_account_id, source_chat_id=str(source_chat_id),
        message_id=str(message_id), kind=kind, categories=(categories or "")[:200],
        groups_planned=int(groups_planned))
    s.add(row)
    return row


async def set_request_delivered(s: AsyncSession, tenant_id: int, source_chat_id: str,
                                message_id: str, delivered: int) -> None:
    r = await s.execute(select(RequestStat).where(
        RequestStat.tenant_id == tenant_id,
        RequestStat.source_chat_id == str(source_chat_id),
        RequestStat.message_id == str(message_id)))
    row = r.scalar_one_or_none()
    if row:
        row.groups_delivered = int(delivered)


async def close_request(s: AsyncSession, tenant_id: int, source_chat_id: str,
                        message_id: str) -> bool:
    """Пометить заявку закрытой (диспетчер отписал «закрыто/готово»)."""
    r = await s.execute(select(RequestStat).where(
        RequestStat.tenant_id == tenant_id,
        RequestStat.source_chat_id == str(source_chat_id),
        RequestStat.message_id == str(message_id)))
    row = r.scalar_one_or_none()
    if row and not row.closed:
        row.closed = True
        row.closed_at = dt.datetime.now(dt.timezone.utc)
        return True
    return False


async def manager_stats(s: AsyncSession, tenant_id: int, days: int = 7) -> list[dict]:
    """Сводка по менеджерам за период: заявок, закрытых, открытых, средний охват.
    Возвращает список dict, отсортированный по числу заявок (по убыванию)."""
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    r = await s.execute(select(RequestStat).where(
        RequestStat.tenant_id == tenant_id,
        RequestStat.created_at >= since))
    rows = list(r.scalars().all())
    by_mgr: dict = {}
    for row in rows:
        m = by_mgr.setdefault(row.manager_tg_id, {
            "manager_tg_id": row.manager_tg_id, "total": 0, "closed": 0,
            "delivered_sum": 0, "planned_sum": 0})
        m["total"] += 1
        if row.closed:
            m["closed"] += 1
        m["delivered_sum"] += row.groups_delivered
        m["planned_sum"] += row.groups_planned
    out = []
    for m in by_mgr.values():
        m["open"] = m["total"] - m["closed"]
        m["avg_reach"] = round(m["delivered_sum"] / m["total"]) if m["total"] else 0
        out.append(m)
    out.sort(key=lambda x: -x["total"])
    return out


async def manager_name(s: AsyncSession, tenant_id: int, tg_id) -> str:
    """Имя менеджера по tg_id (из команды) — для читаемой статистики."""
    if tg_id is None:
        return "владелец / без менеджера"
    r = await s.execute(select(TenantMember).where(
        TenantMember.tenant_id == tenant_id, TenantMember.tg_id == int(tg_id)))
    row = r.scalar_one_or_none()
    if row and row.display_name:
        return row.display_name
    return f"id {tg_id}"
