# -*- coding: utf-8 -*-
"""Дедуп ПЕРЕЖИВАЕТ РЕСТАРТ. Иначе после перезапуска (супервизор поднимает движок
заново, мессенджеры до-доставляют недавние сообщения) та же заявка уходит в сотни
групп ВТОРОЙ раз. В оригинале Арконы для этого был dedup.json.
Запуск: .venv/Scripts/python.exe tests/test_dedup_persist.py"""
import os, sys, pathlib, time
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# ВАЖНО: свой каталог состояния — иначе тест удалял БОЕВОЙ data/dedup.json и писал
# туда мусор, из-за чего живой движок «забывал» разосланные заявки (повторный спам).
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_dedup_persist")
os.environ.setdefault("SAAS_SECRET_KEY", "")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")

from app.engine import manager as M

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


# чистим файл дедупа перед тестом
if os.path.exists(M._DEDUP_FILE):
    os.remove(M._DEDUP_FILE)

TEXT = "нужен самосвал 20т на завтра, щебень"

e1 = M.EngineManager()
dup, _ = e1._is_duplicate(1, 555, TEXT)
check("первая заявка: не дубль", dup is False)
check("файл дедупа создан на диске", os.path.exists(M._DEDUP_FILE))

# «РЕСТАРТ»: новый объект движка поднимает состояние с диска
e2 = M.EngineManager()
check("после рестарта дедуп поднят с диска", len(e2._recent_msgs) > 0)
dup2, _ = e2._is_duplicate(1, 555, TEXT)
check("та же заявка ПОСЛЕ РЕСТАРТА — дубль, повторно не рассылаем", dup2 is True)

# другая заявка после рестарта проходит
dup3, _ = e2._is_duplicate(1, 556, "нужен экскаватор на послезавтра")
check("другая заявка после рестарта рассылается", dup3 is False)

# заявка другого тенанта не блокируется чужим дедупом
dup4, _ = e2._is_duplicate(2, 555, TEXT)
check("тенанты изолированы (у другого тенанта не дубль)", dup4 is False)

# протухшие записи не поднимаются
old = {f"1|txt|{'x'*32}": time.time() - M.DUP_WINDOW_SEC - 10}
import json
with open(M._DEDUP_FILE, "w", encoding="utf-8") as f:
    json.dump(old, f)
e3 = M.EngineManager()
check("протухшие записи (старше окна) не поднимаются", len(e3._recent_msgs) == 0)

# битый файл не роняет старт
with open(M._DEDUP_FILE, "w", encoding="utf-8") as f:
    f.write("{это не json")
e4 = M.EngineManager()
check("битый файл дедупа не роняет движок", isinstance(e4._recent_msgs, dict))

if os.path.exists(M._DEDUP_FILE):
    os.remove(M._DEDUP_FILE)
print(f"\nИТОГ: OK={ok} FAIL={fail}")
sys.exit(1 if fail else 0)
