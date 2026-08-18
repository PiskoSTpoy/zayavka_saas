# -*- coding: utf-8 -*-
"""Сгенерировать ключ шифрования секретов. Впиши результат в .env как SAAS_SECRET_KEY.

    python scripts/gen_key.py

ВАЖНО: этот ключ шифрует все пароли/сессии клиентов. Сохрани его отдельно от БД.
Потеряешь ключ — придётся переподключать все аккаунты заново.
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.crypto import new_key

if __name__ == "__main__":
    print(new_key())
