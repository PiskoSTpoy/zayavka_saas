# -*- coding: utf-8 -*-
"""
ORM-модели (SQLAlchemy 2.0). Одна БД на весь SaaS, разделение по tenant_id.

Сейчас движок форвардера держит состояние в куче JSON-файлов в одной папке
(config.json, dedup.json, cursors.json, bcast_*.json) — это годится для ОДНОЙ
конторы. Здесь всё то же самое, но с колонкой tenant_id, чтобы вести N контор
в одном процессе без пересечений.

Секреты (session, cloud_password, bot_token) хранятся ЗАШИФРОВАННЫМИ
(app.crypto). В открытом виде в БД их нет.
"""
from __future__ import annotations

import datetime as dt
import enum
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class Base(DeclarativeBase):
    pass


# --------------------------- перечисления ------------------------------------
class Platform(str, enum.Enum):
    max = "max"
    whatsapp = "whatsapp"
    telegram = "telegram"


class TenantStatus(str, enum.Enum):
    created = "created"        # компания заведена, бот ещё не создан
    provisioning = "provisioning"  # идёт создание клиентского бота
    active = "active"          # всё работает
    suspended = "suspended"    # подписка кончилась / выключено


class AccountStatus(str, enum.Enum):
    pending = "pending"        # заведён, но не залогинен
    awaiting_code = "awaiting_code"    # ждём код подтверждения от клиента
    awaiting_2fa = "awaiting_2fa"      # ждём облачный пароль
    active = "active"          # авторизован, слушает/рассылает
    banned = "banned"          # заблокирован мессенджером
    error = "error"


class SubStatus(str, enum.Enum):
    pending = "pending"
    active = "active"
    expired = "expired"


# ------------------------------ таблицы --------------------------------------
class Tenant(Base):
    """Компания-клиент SaaS. У каждой — свой Telegram-бот-кабинет."""
    __tablename__ = "tenants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_name: Mapped[str] = mapped_column(String(200), default="")
    # Telegram-пользователь, который оплатил и управляет (владелец кабинета)
    owner_tg_id: Mapped[int] = mapped_column(BigInteger, index=True)

    # Клиентский бот (свой на контору). Токен — ЗАШИФРОВАН.
    client_bot_token_enc: Mapped[str] = mapped_column(Text, default="")
    client_bot_username: Mapped[str] = mapped_column(String(64), default="")
    # ОТКУДА взялся бот кабинета:
    #   'botfather' — создали мы сами через @BotFather с номера владельца сервиса;
    #   'manual'    — клиент принёс токен своего бота.
    # Различать обязательно: у одного Telegram-аккаунта лимит 20 ботов, и его
    # тратят ТОЛЬКО созданные нами. Без этого поля счётчик «сколько слотов
    # осталось» врал бы на каждого клиента, пришедшего со своим ботом.
    bot_source: Mapped[str] = mapped_column(String(16), default="")
    # ОСВОБОЖДЕНИЕ ОТ РЕКЛАМНОЙ ПОДПИСИ. Подпись «📣 Рассылка заявок: @бот»
    # добавляется под заявки клиента и уходит в чужие чаты — для клиента это
    # чужая реклама в его сообщении. Честный обмен: пользуешься бесплатно —
    # упоминаешь нас, платишь — рассылка идёт чистой. Флаг ставится сам при
    # первом успешном платеже, и его же можно выставить руками, если решили
    # освободить конкретную контору (крупный клиент, партнёр, свои кабинеты).
    promo_exempt: Mapped[bool] = mapped_column(Boolean, default=False)
    # ТИХИЕ ЧАСЫ (местное время): в этом окне заявка не уходит сразу, а ждёт
    # утра — ночная рассылка людей только злит, а номер подводит под бан.
    # quiet_from == quiet_to → выключено (значение по умолчанию).
    quiet_from: Mapped[int] = mapped_column(Integer, default=0)
    quiet_to: Mapped[int] = mapped_column(Integer, default=0)
    # Когда бот кабинета зарегистрирован (не равно created_at: контора заводится
    # раньше, бот появляется после оплаты/пробного). По нему считаем «за сутки».
    bot_created_at: Mapped[Optional[dt.datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True)

    status: Mapped[TenantStatus] = mapped_column(
        Enum(TenantStatus), default=TenantStatus.created
    )
    # Анти-бан пейсинг рассылки (настраивается в кабинете):
    #   send_batch_size    — после скольких отправленных групп делать паузу (0 = без пауз);
    #   send_batch_pause_min — длительность паузы в минутах.
    send_batch_size: Mapped[int] = mapped_column(Integer, default=0)
    send_batch_pause_min: Mapped[int] = mapped_column(Integer, default=0)
    # Пауза между пачками в СЕКУНДАХ. Появилась 12.08: клиент шлёт вручную пачками
    # по 5 чатов каждые ~15 секунд и попросил такую же частоту в боте, а в минутах
    # меньше 60 секунд не выразить. Старое поле _min оставлено ради тех, кто настроил
    # паузу до перехода: read берёт _sec, а при нуле поднимает _min × 60.
    send_batch_pause_sec: Mapped[int] = mapped_column(Integer, default=0)
    # Сколько групп-получателей брать на ОДНУ заявку на аккаунт (0 = все подходящие).
    send_per_request: Mapped[int] = mapped_column(Integer, default=20)
    # КАК СЧИТАТЬ ЭТОТ ЛИМИТ, когда номеров несколько:
    #   "per_account" — на КАЖДЫЙ номер (как было всегда). 20 × 7 номеров = 134
    #                   сообщения на одну заявку;
    #   "total"       — ВСЕГО на заявку, поровну между номерами. 20 = 20, каждый
    #                   номер берёт примерно 20/N чатов.
    # Разбор 17.08: владелец был уверен, что тег #общий «размазывает» желаемый
    # охват по номерам поровну. На деле тег ДОБАВЛЯЕТ номера в рассылку, а лимит
    # применяется к каждому отдельно — то есть #общий не ограничивал объём, а
    # умножал его. Отсюда и «вручную я шлю 50 чатов, а бот 100-200».
    # Дефолт "per_account" — прежнее поведение: смена режима меняет охват в разы,
    # это решение владельца, а не молчаливая правка на живых клиентах.
    send_target_scope: Mapped[str] = mapped_column(String(16), default="per_account")
    # РЕЖИМ МАРШРУТИЗАЦИИ. False (по умолчанию) = РАНДОМНАЯ рассылка: заявка уходит
    # в N любых групп по ротации, БЕЗ привязки к типу техники (как просит заказчик).
    # True = «умный» подбор по категориям (профильные чаты типа заявки — первыми).
    smart_routing: Mapped[bool] = mapped_column(Boolean, default=False)
    # ОХВАТ. False (по умолчанию) = #заявка от менеджера уходит ТОЛЬКО по ЕГО чатам
    # (per-manager). True = МАКСИМАЛЬНЫЙ охват: #заявка идёт во все чаты ВСЕХ
    # менеджеров конторы (все подключённые аккаунты рассылают). Тумблер у владельца.
    # Легаси-тумблер «во все чаты всех менеджеров навсегда» — тумблер УБРАН из UI
    # (просьба 04.08: избыточно рядом с разовым тегом #общий, две системы охвата
    # путали друг друга). Поле и репо-функции оставлены — движок их читает — но
    # включить обратно можно только руками в БД, не из кабинета.
    broadcast_all: Mapped[bool] = mapped_column(Boolean, default=False)
    # Приоритет по активности групп: заявки уходят в первую очередь в «живые» чаты.
    # Активной считается группа, где в среднем за сутки >= порога сообщений.
    activity_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    active_min_profile: Mapped[int] = mapped_column(Integer, default=50)   # профильные
    active_min_common: Mapped[int] = mapped_column(Integer, default=100)   # общие
    # Отсев МЁРТВЫХ чатов: не слать в группу, где в среднем меньше N сообщений в
    # сутки (0 = не отсеивать). Применяется только после нескольких дней наблюдения,
    # иначе свежие группы без статистики были бы выключены незаслуженно.
    dead_max_per_day: Mapped[int] = mapped_column(Integer, default=0)
    # Лестница активности: пороги сообщений в сутки, по которым заявка спускается.
    # На каждой ступени сначала профильные чаты, потом общие — живой общий чат
    # полезнее мёртвого профильного.
    activity_ladder: Mapped[str] = mapped_column(String(64), default="50,25,15")
    # Реферальная программа: какой тенант привёл этого клиента (за оплату реферер
    # получает процент). NULL — пришёл сам.
    referred_by_tenant_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("tenants.id"), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    accounts: Mapped[list["Account"]] = relationship(back_populates="tenant", cascade="all, delete-orphan")
    categories: Mapped[list["Category"]] = relationship(back_populates="tenant", cascade="all, delete-orphan")
    groups: Mapped[list["DestGroup"]] = relationship(back_populates="tenant", cascade="all, delete-orphan")
    sources: Mapped[list["SourceChat"]] = relationship(back_populates="tenant", cascade="all, delete-orphan")
    subscription: Mapped[Optional["Subscription"]] = relationship(
        back_populates="tenant", uselist=False, cascade="all, delete-orphan"
    )


class Subscription(Base):
    __tablename__ = "subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), unique=True, index=True)
    plan: Mapped[str] = mapped_column(String(64), default="basic")
    status: Mapped[SubStatus] = mapped_column(Enum(SubStatus), default=SubStatus.pending)
    paid_until: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    tenant: Mapped["Tenant"] = relationship(back_populates="subscription")


class Account(Base):
    """Подключённый аккаунт-рассыльщик (живой номер) конторы на платформе."""
    __tablename__ = "accounts"
    __table_args__ = (UniqueConstraint("tenant_id", "platform", "phone", name="uq_acc"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    platform: Mapped[Platform] = mapped_column(Enum(Platform))
    phone: Mapped[str] = mapped_column(String(32), default="")
    label: Mapped[str] = mapped_column(String(100), default="")
    # Менеджер, который подключил этот аккаунт (team-член). Заявки, пришедшие на
    # ЕГО аккаунт-источник, рассылаются только по группам ЕГО аккаунтов. NULL —
    # аккаунт подключил владелец / старые тенанты (тогда работает общий пул).
    manager_tg_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    # Собственный user-id аккаунта в его мессенджере (MAX profile id / Telegram id).
    # Заполняется при старте воркера. По нему опознаём АВТОРА заявки: когда менеджер
    # пишет #заявка в общий чат-источник, его sender-id совпадает с self_uid ЕГО
    # подключённого аккаунта → рассылаем «от его лица», а не от аккаунта-слушателя.
    self_uid: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    # Секреты — ЗАШИФРОВАНЫ (app.crypto). session — строка/файл сессии платформы.
    session_enc: Mapped[str] = mapped_column(Text, default="")
    cloud_password_enc: Mapped[str] = mapped_column(Text, default="")
    proxy: Mapped[str] = mapped_column(String(200), default="")
    # УСТРОЙСТВО, которым аккаунт представляется мессенджеру (Telegram:
    # device_model|system_version|app_version через «|»). Хранится В БАЗЕ, а не
    # вычисляется на лету, потому что оно обязано быть НЕИЗМЕННЫМ: настоящий
    # телефон не превращается в другую модель при каждом перезапуске сервиса.
    # Пока профиль считался из account_id формулой, любая правка формулы меняла
    # «устройство» у всех живых сессий разом — 17.08 так и вышло дважды за день
    # (сначала появление профилей вместо дефолтов Telethon, потом замена
    # остатка от деления на хэш). Для сессии, авторизованной ДО появления этого
    # поля, пустая строка означает «оставить как есть» — см. telegram_adapter.
    device_fp: Mapped[str] = mapped_column(String(200), default="")

    status: Mapped[AccountStatus] = mapped_column(Enum(AccountStatus), default=AccountStatus.pending)
    is_source: Mapped[bool] = mapped_column(Boolean, default=False)  # с этого аккаунта слушаем заявки
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    tenant: Mapped["Tenant"] = relationship(back_populates="accounts")


class SourceChat(Base):
    """Чат-источник заявок («Незакрытые заявки {Контора}»)."""
    __tablename__ = "source_chats"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    platform: Mapped[Platform] = mapped_column(Enum(Platform))
    chat_id: Mapped[str] = mapped_column(String(64))  # id может быть большим/отрицательным
    title: Mapped[str] = mapped_column(String(200), default="")
    # Ссылка-приглашение в группу (если бот её создавал) — чтобы клиент мог ПЕРЕЙТИ
    # в уже созданную группу, а не плодить новые.
    invite_link: Mapped[str] = mapped_column(String(300), default="")

    tenant: Mapped["Tenant"] = relationship(back_populates="sources")


class ReportChat(Base):
    """Отдельный чат для отчётов о рассылке (как report_chat_id в Арконе).
    Сюда после каждой заявки падает сводка: что и в сколько групп ушло + текст."""
    __tablename__ = "report_chats"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), unique=True, index=True)
    platform: Mapped[Platform] = mapped_column(Enum(Platform))
    chat_id: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(200), default="")
    # Ссылка-приглашение в группу отчётов (если бот её создавал) — для перехода.
    invite_link: Mapped[str] = mapped_column(String(300), default="")


class Category(Base):
    """Тип техники (маршрут). Аналог routes[] в config.json текущего бота."""
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))            # «Манипулятор», «Самосвал» …
    keywords: Mapped[list] = mapped_column(JSON, default=list)  # слова-триггеры

    tenant: Mapped["Tenant"] = relationship(back_populates="categories")
    groups: Mapped[list["DestGroup"]] = relationship(back_populates="category")


class DestGroup(Base):
    """Группа-получатель. category_id=NULL → общий пул (шлём во всё)."""
    __tablename__ = "dest_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    account_id: Mapped[Optional[int]] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    platform: Mapped[Platform] = mapped_column(Enum(Platform))
    group_id: Mapped[str] = mapped_column(String(80))
    title: Mapped[str] = mapped_column(String(200), default="")
    category_id: Mapped[Optional[int]] = mapped_column(ForeignKey("categories.id"), nullable=True)
    # ОСТАЛЬНЫЕ типы техники, названные в заголовке чата (JSON-список id категорий).
    #
    # Зачем. Название часто перечисляет несколько типов: «Аренда Кранов, Автовышек,
    # Манипуляторов», «ЭВАКУАТОРЫ-Тралы Москва», «ТРАЛЫ ШАЛАНДЫ». Одного category_id
    # им мало: чат про краны/вышки/манипуляторы получал ТОЛЬКО манипуляторы, а
    # заявки на автокран и автовышку проходили мимо — молча, без единой ошибки в
    # логе. Замер на живой базе 11.08: таких чатов 115 из 827.
    #
    # Раньше дыру частично затыкал флаг «универсальный» (шлём туда всё подряд), но
    # он же и создавал инцидент 10.08 — в чат тралов сыпались катки и миксеры, и
    # админ выгнал наш номер. Теперь честно: чат получает заявки по ВСЕМ типам,
    # которые сам назвал, и ничего сверх них.
    extra_cats: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    is_free_tech: Mapped[bool] = mapped_column(Boolean, default=False)  # чат «свободная техника»
    # УНИВЕРСАЛЬНАЯ группа («Спецтехника Москва», «Аренда техники СЗАО»): там ищут
    # ЛЮБУЮ технику, поэтому она получает КАЖДУЮ заявку — сверх профильных чатов
    # по категории. Ставится автоподбором по названию, правится вручную.
    is_universal: Mapped[bool] = mapped_column(Boolean, default=False)
    # ЧС / чёрный список: чат для жалоб и пробивки контрагентов. Получает ТОЛЬКО
    # сообщения с тегом #чс и НИКОГДА обычные заявки (иначе это спам не по адресу).
    is_blacklist: Mapped[bool] = mapped_column(Boolean, default=False)
    # ЭКИПАЖ / МАШИНИСТЫ: чат, где сидят ЛЮДИ (свои машинисты, водители, вакансии),
    # а не заказчики техники. Реальный инцидент 01.08: заявка на экскаватор-погрузчик
    # улетела в «Экипаж (машинисты)» — внутренний чат конторы. Такие чаты получают
    # ТОЛЬКО сообщения с тегом #машинист и никогда заявки на технику.
    is_crew: Mapped[bool] = mapped_column(Boolean, default=False)
    # РУЧНАЯ РАЗМЕТКА. Владелец сам указал роль чата в «Кому что слать» — значит
    # авто-фильтр по названию к этой строке больше не применяется. Без флага
    # суточная перепроверка (recheck_groups) на следующий же день сбрасывала бы
    # выбор человека обратно к вердикту по имени: внутренний чат «Экипаж» без
    # слова-маркера в названии снова начинал бы получать заявки на технику.
    role_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    # Здоровье получателя: сколько раз ПОДРЯД не удалось отправить. При достижении
    # порога группа отключается (disabled), чтобы не долбиться в мёртвый чат вечно
    # (напр. TOPIC_CLOSED / кик из группы / нет прав писать).
    fail_streak: Mapped[int] = mapped_column(Integer, default=0)
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)

    tenant: Mapped["Tenant"] = relationship(back_populates="groups")
    category: Mapped[Optional["Category"]] = relationship(back_populates="groups")


class Payment(Base):
    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    provider: Mapped[str] = mapped_column(String(32), default="yookassa")
    external_id: Mapped[str] = mapped_column(String(128), default="")
    amount_rub: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(32), default="pending")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class Proxy(Base):
    """Пул прокси (Фаза 3). Один IP на аккаунт, чтобы бан не задевал соседей."""
    __tablename__ = "proxies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    url: Mapped[str] = mapped_column(String(200), unique=True)
    assigned_account_id: Mapped[Optional[int]] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class PendingReferral(Base):
    """Кто кого привёл — ДО того, как приглашённый оформил свою контору.

    Реф-ссылка `?start=ref_<tid>` открывается на /start, а тенант приглашённого
    создаётся позже (на шаге ввода названия компании). Между этими моментами и
    держим связку здесь, по tg_id приглашённого. При создании его тенанта связка
    переносится в Tenant.referred_by_tenant_id и удаляется отсюда.
    """
    __tablename__ = "pending_referrals"

    referred_tg_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    referrer_tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class ReferralEarning(Base):
    """Начисление рефереру за оплату приведённого клиента (30% от платежа).

    Выплата — вручную владельцем сервиса (в USDT), поэтому храним статус paid_out.
    Одна строка на платёж (external_id уникален) — повторная обработка того же
    платежа не начислит дважды.
    """
    __tablename__ = "referral_earnings"
    __table_args__ = (
        UniqueConstraint("payment_external_id", name="uq_referral_payment"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    referrer_tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    referred_tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"))
    payment_external_id: Mapped[str] = mapped_column(String(128), default="")
    amount_rub: Mapped[int] = mapped_column(Integer, default=0)  # 30% от платежа
    paid_out: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class RequestStat(Base):
    """Одна строка на пойманную заявку — для аналитики владельца по менеджерам.

    Считаем: кто (manager_tg_id) сколько заявок сделал, сколько закрыто/открыто,
    какой был охват рассылки (запланировано/доставлено групп). «Закрыто» проставляем,
    когда диспетчер правит сообщение-заявку словом закрыт/готово/отработан.
    """
    __tablename__ = "request_stats"
    __table_args__ = (
        UniqueConstraint("tenant_id", "source_chat_id", "message_id", name="uq_reqstat_msg"),
        Index("ix_reqstat_lookup", "tenant_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    manager_tg_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    source_account_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    source_chat_id: Mapped[str] = mapped_column(String(80), default="")
    message_id: Mapped[str] = mapped_column(String(80), default="")
    kind: Mapped[str] = mapped_column(String(32), default="Заявка")  # Заявка | Свободная техника
    categories: Mapped[str] = mapped_column(String(200), default="")  # типы техники через запятую
    groups_planned: Mapped[int] = mapped_column(Integer, default=0)
    groups_delivered: Mapped[int] = mapped_column(Integer, default=0)
    closed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    closed_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class SentMessage(Base):
    """Одно разосланное сообщение в конкретном чате — чтобы поймать ОТВЕТ на него.

    Зачем. Сегодня сервис отвечает клиенту на вопрос «сколько мы разослали»,
    но не на вопрос «а толк-то был». Владелец видит 817 сообщений за сутки и не
    знает, откликнулся ли хоть кто-нибудь. Это разница между «мы поработали» и
    «мы привели вам заказ» — и платят именно за второе.

    Ссылки на отправленные сообщения и так собираются (sent_refs для кнопки
    «Отменить и удалить»), но живут в памяти до конца рассылки. Здесь они
    сохраняются, чтобы пришедший через час ответ было с чем сопоставить.

    Строки живут недолго: смысл есть только пока по заявке могут ответить
    (сутки-двое), потом их чистит уборщик — иначе таблица растёт на 800 строк
    в день на одного клиента.
    """
    __tablename__ = "sent_messages"
    __table_args__ = (
        # Ищем всегда по «в каком чате какое сообщение» — на этом и строим индекс.
        Index("ix_sent_lookup", "platform", "chat_id", "msg_ref"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    platform: Mapped[Platform] = mapped_column(Enum(Platform))
    chat_id: Mapped[str] = mapped_column(String(80))
    # id сообщения внутри мессенджера (WAMessageKey.id / TG msg.id / MAX msg.id)
    msg_ref: Mapped[str] = mapped_column(String(120))
    # какой заявке принадлежит — чтобы посчитать отклики по конкретной заявке
    request_msg_id: Mapped[str] = mapped_column(String(64), default="")
    manager_tg_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    sent_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    # сколько человек ответили на это сообщение
    replies: Mapped[int] = mapped_column(Integer, default=0)


class RequestReply(Base):
    """Ответ живого человека на нашу заявку — то, ради чего всё и затевалось."""
    __tablename__ = "request_replies"
    __table_args__ = (
        # Один и тот же ответ не должен посчитаться дважды при повторном опросе
        # воркера: id сообщения в мессенджере уникален внутри чата.
        UniqueConstraint("platform", "chat_id", "reply_ref", name="uq_reply_once"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    platform: Mapped[Platform] = mapped_column(Enum(Platform))
    chat_id: Mapped[str] = mapped_column(String(80))
    chat_title: Mapped[str] = mapped_column(String(200), default="")
    reply_ref: Mapped[str] = mapped_column(String(120))     # id сообщения-ответа
    request_msg_id: Mapped[str] = mapped_column(String(64), default="")
    author: Mapped[str] = mapped_column(String(200), default="")   # кто ответил
    author_id: Mapped[str] = mapped_column(String(80), default="")
    text: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    # показан ли владельцу в сводке
    notified: Mapped[bool] = mapped_column(Boolean, default=False)


class DelayedRequest(Base):
    """Заявка, поданная в «тихие часы» и ждущая утра.

    Зачем. Сейчас заявка уходит в чаты в любое время суток — в том числе в два
    ночи. Люди в этих чатах спят, реакции всё равно не будет, а раздражение и
    жалобы на номер копятся: именно за ночной шум чаще всего и прилетает бан.
    Менеджеру при этом удобно занести заявку сразу, как узнал.

    Поэтому заявка не теряется и не уходит немедленно, а ждёт начала рабочего
    окна и рассылается сама. В памяти держать нельзя — перезапуск бота (а он
    случается) потерял бы всё, что накопилось за ночь.
    """
    __tablename__ = "delayed_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    # Всё, что нужно, чтобы разослать заявку позже ровно так же, как сейчас.
    chat_id: Mapped[str] = mapped_column(String(64), default="")
    message_id: Mapped[str] = mapped_column(String(64), default="")
    text: Mapped[str] = mapped_column(Text, default="")
    manager_tg_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    source_account_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    # Когда наступит рабочее окно и заявку можно рассылать.
    send_after: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), index=True)
    # Отправлена — строку не удаляем, чтобы владелец видел историю переносов.
    sent_at: Mapped[Optional[dt.datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True)
    # Менеджер передумал ждать и отменил перенос.
    cancelled: Mapped[bool] = mapped_column(Boolean, default=False)


class AppSetting(Base):
    """Глобальные настройки сервиса (одни на весь SaaS), которыми управляет
    супер-админ из ГЛАВНОГО бота. Простое key-value, чтобы добавлять флаги без
    миграций схемы. Пример: promo_enabled, promo_text.
    """
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class TenantMember(Base):
    """Дополнительный пользователь кабинета помимо владельца.

    Смысл: одна оплата → один кабинет → несколько сотрудников работают внутри.
    Раньше в кабинет пускало ТОЛЬКО tenants.owner_tg_id (middleware _only_owner),
    и чтобы дать доступ коллеге, приходилось платить заново. Теперь владелец через
    экран «👥 Команда» выпускает одноразовые инвайты и добавляет коллег без
    доплат — они пользуются тем же кабинетом с ограниченными правами.
    """
    __tablename__ = "tenant_members"
    __table_args__ = (
        UniqueConstraint("tenant_id", "tg_id", name="uq_tenant_member"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, index=True)
    display_name: Mapped[str] = mapped_column(String(120), default="")
    # "owner" — тот, кто оплатил (по одному на тенант). "member" — обычный сотрудник.
    # Права: команду видит и правит только owner; всё остальное — оба.
    role: Mapped[str] = mapped_column(String(16), default="member")
    # Просьба 04.08: тег #общий (разовый максимальный охват на одну заявку) — НЕ
    # общий тумблер «все сотрудники или никто», а разрешение НА КАЖДОГО менеджера
    # отдельно. Владелец может доверить тег одному, не давая другому (не все
    # одинаково аккуратны — «кто-то может агрессировать»). Владельца эта колонка
    # не касается: он использует #общий всегда, независимо от значения здесь.
    can_use_common_tag: Mapped[bool] = mapped_column(Boolean, default=False)
    added_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class TeamInvite(Base):
    """ПОСТОЯННАЯ пригласительная ссылка в кабинет тенанта (просьба 04.08).

    Владелец в «👥 Команда» → «➕ Пригласить» получает deep-link на клиентский
    бот вида t.me/<bot>?start=team_<TOKEN>. Любой, кто открывает ссылку, бот
    ловит /start с этим токеном и добавляет пользователя в TenantMember —
    ссылка НЕ одноразовая: ей может воспользоваться несколько разных людей (до
    лимита мест), а вышедший из команды сотрудник может вернуться той же
    ссылкой. used_by_tg_id/used_at — кто/когда воспользовался ПОСЛЕДНИМ (для
    информации, не блокировка). revoked — единственный способ окончательно
    закрыть ссылку. Токен — random_urlsafe(24).
    """
    __tablename__ = "team_invites"

    token: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    created_by_tg_id: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    used_by_tg_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    used_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)


class GroupActivity(Base):
    """Дневная активность чата: сколько сообщений в нём было за сутки.

    Считаем ВСЕ входящие сообщения, которые видит аккаунт (до фильтра источника),
    и складываем по дням. По этим числам заявки уходят в первую очередь в «живые»
    группы, а не в мёртвые: активной считается группа со средним >= порога в сутки.
    Ключ (tenant_id, platform, chat_id, day) — одна строка на чат в сутки.
    """
    __tablename__ = "group_activity"
    __table_args__ = (
        UniqueConstraint("tenant_id", "platform", "chat_id", "day", name="uq_activity_day"),
        Index("ix_activity_lookup", "tenant_id", "platform", "day"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    platform: Mapped[Platform] = mapped_column(Enum(Platform))
    chat_id: Mapped[str] = mapped_column(String(80))
    day: Mapped[dt.date] = mapped_column(Date)
    msg_count: Mapped[int] = mapped_column(Integer, default=0)


class MarketplaceSubscriber(Base):
    """Человек (владелец техники), подписанный на бота-маркетплейс заказов
    (просьба 04.08 — прототип по образцу конкурента Yellty: он сам открывает
    отдельного бота, тапает интересующие категории техники и получает пуш
    каждый раз, когда приходит заявка этой категории — НЕ через групповые чаты,
    а личным сообщением. Пока отдельный бот/процесс от основного кабинета,
    задел на будущую интеграцию — привязан к tenant_id, чьи категории показывает.
    """
    __tablename__ = "marketplace_subscribers"

    tg_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    display_name: Mapped[str] = mapped_column(String(120), default="")
    joined_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class MarketplaceSubscription(Base):
    """Какие категории техники интересуют подписчика — тап по кнопке ставит/снимает
    подписку (как чекбокс у Yellty). Одна строка = одна категория у одного tg_id."""
    __tablename__ = "marketplace_subscriptions"
    __table_args__ = (
        UniqueConstraint("tg_id", "category_id", name="uq_mkt_sub"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, index=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class MaxLead(Base):
    """Человек, который САМ писал в чате спецтехники (просьба 06.08: лидогенерация
    для нашего сервиса — не заявка на технику, а потенциальный клиент рассылки).
    Импортируется чтением истории чата (см. MaxAccount.fetch_senders) — НИКОМУ
    ничего не отправляется автоматически при импорте, только собираем список для
    ручного/последующего решения владельца, кому и как написать."""
    # Имя таблицы историческое: сначала лиды собирались только из MAX. Теперь
    # сюда же ложатся Telegram и WhatsApp (колонка platform), а таблицу не
    # переименовываем — в ней живые данные, а переименование в SQLite означает
    # пересоздание ради косметики.
    __tablename__ = "max_leads"
    __table_args__ = (
        # Уникальность ПО ПЛАТФОРМЕ: external_id у мессенджеров свои и вполне
        # могут совпасть числом (id пользователя MAX и id пользователя Telegram).
        # Со старым ограничением (tenant_id, external_id) такое совпадение
        # означало бы, что телеграмный лид молча не запишется.
        UniqueConstraint("tenant_id", "platform", "external_id", name="uq_lead_platform"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id"), index=True)
    # Откуда лид. Значение по умолчанию — max: все ранее собранные строки
    # (313 боевых на 10.08) пришли именно оттуда.
    platform: Mapped[Platform] = mapped_column(Enum(Platform), default=Platform.max)
    # С какого именно аккаунта увиден — у конторы их несколько, и полезно знать,
    # чей менеджер «владеет» контактом.
    account_id: Mapped[Optional[int]] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    external_id: Mapped[str] = mapped_column(String(64))  # id автора внутри платформы
    # Телефон в нормальном виде (только цифры), когда платформа его отдаёт:
    # у WhatsApp это сам jid, у Telegram — если открыт в профиле. Нужен, чтобы
    # схлопывать ОДНОГО человека, пришедшего из разных мессенджеров.
    phone: Mapped[str] = mapped_column(String(32), default="")
    username: Mapped[str] = mapped_column(String(64), default="")   # @ник, если есть
    display_name: Mapped[str] = mapped_column(String(200), default="")
    source_chat_id: Mapped[str] = mapped_column(String(64), default="")
    source_chat_title: Mapped[str] = mapped_column(String(200), default="")
    sample_text: Mapped[str] = mapped_column(String(300), default="")
    msg_count: Mapped[int] = mapped_column(Integer, default=1)
    first_seen_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    # Контакт ЕЩЁ НЕ отправлен — владелец решает вручную (или отдельным шагом
    # запускает рассылку по этим лидам). Импорт сам по себе ничего не шлёт.
    contacted_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # СКОЛЬКО РАЗ ПИСАЛИ. Одного касания мало: человек прочитал холодное
    # сообщение и забыл, а напомнить о себе нам сейчас нечем — contacted_at
    # просто говорит «уже писали» и закрывает контакт навсегда. Счётчик даёт
    # второе касание через несколько дней и при этом жёстко ограничивает его:
    # два сообщения — предложение, третье и дальше — навязчивость и жалобы.
    touch_count: Mapped[int] = mapped_column(Integer, default=0)
    # Когда написали в ПОСЛЕДНИЙ раз (contacted_at хранит первое касание и
    # используется как признак «этому уже писали» в куче мест — не трогаем его).
    last_touch_at: Mapped[Optional[dt.datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True)
