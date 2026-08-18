# -*- coding: utf-8 -*-
"""
Шифрование секретов клиентов (сессии мессенджеров, облачные 2FA-пароли).

Мы храним чужие учётные данные — они ОБЯЗАНЫ лежать зашифрованными. Симметричное
шифрование Fernet (AES-128-CBC + HMAC), ключ — в .env (SAAS_SECRET_KEY), не в коде
и не в БД. Потеря ключа = потеря доступа ко всем подключённым аккаунтам, поэтому
ключ бэкапится отдельно от БД.
"""
from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken

from app import config


class SecretsBox:
    """Обёртка над Fernet. Создаётся один раз, переиспользуется."""

    def __init__(self, key: str | None = None):
        key = key or config.SECRET_KEY
        if not key:
            raise RuntimeError(
                "SAAS_SECRET_KEY не задан. Сгенерируй ключ: python scripts/gen_key.py "
                "и впиши его в .env — без него нельзя безопасно хранить пароли клиентов."
            )
        self._f = Fernet(key.encode("utf-8") if isinstance(key, str) else key)

    def encrypt(self, plaintext: str | bytes) -> str:
        if plaintext is None:
            return ""
        if isinstance(plaintext, str):
            plaintext = plaintext.encode("utf-8")
        return self._f.encrypt(plaintext).decode("ascii")

    def decrypt(self, token: str | bytes) -> str:
        if not token:
            return ""
        if isinstance(token, str):
            token = token.encode("ascii")
        try:
            return self._f.decrypt(token).decode("utf-8")
        except InvalidToken as e:
            raise RuntimeError(
                "Не удалось расшифровать секрет — вероятно, сменился SAAS_SECRET_KEY. "
                "Восстанови прежний ключ из бэкапа."
            ) from e


def new_key() -> str:
    """Сгенерировать новый ключ Fernet (для scripts/gen_key.py)."""
    return Fernet.generate_key().decode("ascii")


# Ленивый синглтон, чтобы не создавать Fernet на каждый вызов.
_box: SecretsBox | None = None


def box() -> SecretsBox:
    global _box
    if _box is None:
        _box = SecretsBox()
    return _box
