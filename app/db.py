# -*- coding: utf-8 -*-
"""
Асинхронный доступ к БД (SQLAlchemy 2.0 async).

Одна точка входа: get_session() как async-контекст. Строка подключения — из
config.DATABASE_URL. SQLite по умолчанию; смена на Postgres — только в .env.
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app import config
from app.models import Base

_engine = create_async_engine(config.DATABASE_URL, echo=False, future=True)
_Session = async_sessionmaker(_engine, expire_on_commit=False, class_=AsyncSession)


# Колонки, добавленные после первого релиза. Держим схему существующих БД в
# соответствии с моделями (SQLite не умеет ALTER через create_all).
# таблица -> {колонка: SQL-тип с DEFAULT}
_ADDED_COLUMNS: dict[str, dict[str, str]] = {
    "tenants": {
        "send_batch_size": "INTEGER DEFAULT 0",
        "send_batch_pause_min": "INTEGER DEFAULT 0",
        "send_batch_pause_sec": "INTEGER DEFAULT 0",
        "send_per_request": "INTEGER DEFAULT 20",
        # per_account (как было) | total — см. models.py::send_target_scope
        "send_target_scope": "VARCHAR(16) DEFAULT 'per_account'",
        "smart_routing": "INTEGER DEFAULT 0",
        "broadcast_all": "INTEGER DEFAULT 0",
        "activity_enabled": "INTEGER DEFAULT 1",
        "active_min_profile": "INTEGER DEFAULT 50",
        "active_min_common": "INTEGER DEFAULT 100",
        "dead_max_per_day": "INTEGER DEFAULT 0",
        "activity_ladder": "VARCHAR(64) DEFAULT '50,25,15'",
        "referred_by_tenant_id": "INTEGER",
        # откуда бот кабинета: 'botfather' (тратит лимит 20) или 'manual'
        "bot_source": "VARCHAR(16) DEFAULT ''",
        "bot_created_at": "TIMESTAMP",
        # освобождение от рекламной подписи под заявками (ставится при оплате)
        "promo_exempt": "INTEGER DEFAULT 0",
        # тихие часы: заявка ждёт утра вместо ночной рассылки (0/0 — выключено)
        "quiet_from": "INTEGER DEFAULT 0",
        "quiet_to": "INTEGER DEFAULT 0",
    },
    "dest_groups": {
        "fail_streak": "INTEGER DEFAULT 0",
        "disabled": "INTEGER DEFAULT 0",
        "is_universal": "INTEGER DEFAULT 0",
        "is_blacklist": "INTEGER DEFAULT 0",
        "is_crew": "INTEGER DEFAULT 0",
        "role_locked": "INTEGER DEFAULT 0",
        # остальные типы техники из названия чата (JSON-список id категорий)
        "extra_cats": "VARCHAR(200)",
    },
    "accounts": {
        "manager_tg_id": "BIGINT",
        "self_uid": "VARCHAR(64)",
        # device_model|system_version|app_version — фиксируется один раз, чтобы
        # «устройство» аккаунта не менялось при правках кода (см. models.py).
        "device_fp": "VARCHAR(200) DEFAULT ''",
    },
    "source_chats": {
        "invite_link": "VARCHAR(300) DEFAULT ''",
    },
    "report_chats": {
        "invite_link": "VARCHAR(300) DEFAULT ''",
    },
    "tenant_members": {
        "can_use_common_tag": "INTEGER DEFAULT 0",
    },
    "max_leads": {
        # сколько раз писали человеку и когда в последний раз — для второго
        # касания холодной рассылки (первое касание отмечено в contacted_at)
        "touch_count": "INTEGER DEFAULT 0",
        "last_touch_at": "TIMESTAMP",
    },
}


def _migrate_columns(conn) -> None:
    """Добавить недостающие колонки в уже существующие таблицы (идемпотентно).

    Без этого БД, созданная старой версией, расходится с моделями: запросы падают
    на «no such column», а ручные ALTER-ы забываются при переносе на другую машину.
    """
    from sqlalchemy import inspect, text
    insp = inspect(conn)
    existing_tables = set(insp.get_table_names())
    for table, columns in _ADDED_COLUMNS.items():
        if table not in existing_tables:
            continue  # свежая БД — create_all уже создал с нужными колонками
        have = {c["name"] for c in insp.get_columns(table)}
        for name, ddl in columns.items():
            if name not in have:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


def _migrate_leads_multiplatform(conn) -> None:
    """Перевести таблицу лидов на мультиплатформенность (10.08).

    Лиды начинались как «кто пишет в MAX-чатах»: уникальность стояла по
    (tenant_id, external_id). Теперь их собирают ещё из Telegram и WhatsApp, а
    id пользователя у мессенджеров свои и вполне могут совпасть числом — со
    старым ограничением телеграмный лид с тем же id молча не записался бы.
    Нужное ограничение — (tenant_id, platform, external_id).

    В SQLite UNIQUE вшит в CREATE TABLE (виден как sqlite_autoindex), отдельным
    DROP INDEX его не снять — только пересборкой таблицы. Делаем это здесь, а не
    руками, чтобы схема догонялась сама на любой машине.

    Идемпотентно: если старого ограничения уже нет — выходим сразу.
    """
    from sqlalchemy import inspect, text
    insp = inspect(conn)
    if "max_leads" not in set(insp.get_table_names()):
        return                      # свежая БД — create_all сделал сразу верно
    ddl = conn.execute(text(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='max_leads'"
    )).scalar() or ""
    if "uq_max_lead" not in ddl:
        return                      # уже мигрировано
    before = conn.execute(text("SELECT COUNT(*) FROM max_leads")).scalar() or 0
    conn.execute(text("ALTER TABLE max_leads RENAME TO max_leads_old"))
    conn.execute(text("""
        CREATE TABLE max_leads (
            id INTEGER NOT NULL,
            tenant_id INTEGER NOT NULL,
            platform VARCHAR(9) NOT NULL DEFAULT 'max',
            account_id INTEGER,
            external_id VARCHAR(64) NOT NULL,
            phone VARCHAR(32) NOT NULL DEFAULT '',
            username VARCHAR(64) NOT NULL DEFAULT '',
            display_name VARCHAR(200) NOT NULL DEFAULT '',
            source_chat_id VARCHAR(64) NOT NULL DEFAULT '',
            source_chat_title VARCHAR(200) NOT NULL DEFAULT '',
            sample_text VARCHAR(300) NOT NULL DEFAULT '',
            msg_count INTEGER NOT NULL DEFAULT 1,
            first_seen_at DATETIME NOT NULL,
            contacted_at DATETIME,
            PRIMARY KEY (id),
            CONSTRAINT uq_lead_platform UNIQUE (tenant_id, platform, external_id),
            FOREIGN KEY(tenant_id) REFERENCES tenants (id),
            FOREIGN KEY(account_id) REFERENCES accounts (id)
        )
    """))
    # Всё, что собрано до сегодня, пришло из MAX — так и помечаем.
    conn.execute(text("""
        INSERT INTO max_leads (id, tenant_id, platform, account_id, external_id,
                               phone, username, display_name, source_chat_id,
                               source_chat_title, sample_text, msg_count,
                               first_seen_at, contacted_at)
        SELECT id, tenant_id, 'max', NULL, external_id,
               '', '', display_name, source_chat_id,
               source_chat_title, sample_text, msg_count,
               first_seen_at, contacted_at
        FROM max_leads_old
    """))
    after = conn.execute(text("SELECT COUNT(*) FROM max_leads")).scalar() or 0
    if after != before:
        # Не удаляем исходник и валимся громко: лучше упасть на старте, чем
        # молча продолжить с половиной базы лидов.
        raise RuntimeError(
            f"миграция лидов: перенесено {after} из {before} строк — "
            f"исходная таблица оставлена как max_leads_old, разберитесь вручную")
    conn.execute(text("DROP TABLE max_leads_old"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_max_leads_tenant_id "
                      "ON max_leads (tenant_id)"))


async def init_db() -> None:
    """Создать таблицы, если их ещё нет, и догнать схему по колонкам. Идемпотентно."""
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_migrate_columns)
        await conn.run_sync(_migrate_leads_multiplatform)


@asynccontextmanager
async def get_session():
    """async with get_session() as s: ... — авто-commit при успехе, rollback при ошибке."""
    session: AsyncSession = _Session()
    try:
        yield session
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()


async def dispose() -> None:
    await _engine.dispose()
