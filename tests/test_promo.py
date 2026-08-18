# -*- coding: utf-8 -*-
"""Рекламная подпись под заявками + глобальный тумблер (супер-админ).
Запуск: .venv/Scripts/python.exe tests/test_promo.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_promo.db'}"
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")
_dbf = ROOT / "data" / "test_promo.db"
if _dbf.exists():
    _dbf.unlink()

from app.db import init_db, get_session
from app import repo

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


def _footer(promo, bot_username):
    """Повторяет логику склейки подписи из manager._dispatch."""
    if not (promo.get("enabled") and promo.get("text")):
        return ""
    bot_at = f"@{bot_username}" if bot_username else ""
    return promo["text"].replace("{bot}", bot_at).strip()


async def main():
    await init_db()

    # ── по умолчанию выключена ──
    async with get_session() as s:
        p = await repo.get_promo(s)
        check("по умолчанию реклама ВЫКЛючена", p["enabled"] is False)
        check("текст по умолчанию содержит плейсхолдер {bot}", "{bot}" in p["text"])

    # ── подпись НЕ добавляется, пока выключено ──
    async with get_session() as s:
        p = await repo.get_promo(s)
    check("выключено → подписи нет", _footer(p, "rosilkabot") == "")

    # ── включаем ──
    async with get_session() as s:
        await repo.set_promo_enabled(s, True)
    async with get_session() as s:
        p = await repo.get_promo(s)
    check("тумблер включил рекламу", p["enabled"] is True)
    f = _footer(p, "rosilkabotglavniy_bot")
    check("подпись подставила имя бота", "@rosilkabotglavniy_bot" in f)
    check("в подписи нет остатка {bot}", "{bot}" not in f)

    # ── склейка текста рассылки как в движке ──
    clean = "Нужен манипулятор 10т, Москва, завтра"
    bcast = f"{clean}\n\n{f}"
    check("текст заявки цел в рассылке", clean in bcast)
    check("подпись идёт ПОСЛЕ текста заявки", bcast.index(clean) < bcast.index("@rosilkab"))

    # ── редактирование текста подписи ──
    async with get_session() as s:
        await repo.set_promo_text(s, "Реклама тут {bot} двигай технику")
    async with get_session() as s:
        p = await repo.get_promo(s)
    check("текст подписи обновлён", "двигай технику" in p["text"])
    check("новый текст всё ещё подставляет бота",
          "@X" in _footer(p, "X"))

    # ── выключаем обратно ──
    async with get_session() as s:
        await repo.set_promo_enabled(s, False)
    async with get_session() as s:
        p = await repo.get_promo(s)
    check("тумблер выключил рекламу", p["enabled"] is False)
    check("после выключения подписи снова нет", _footer(p, "X") == "")

    # ── пустой текст не ломает (fallback на дефолт) ──
    async with get_session() as s:
        await repo.set_promo_text(s, "")
        p = await repo.get_promo(s)
    check("пустой текст → дефолтная подпись", "{bot}" in p["text"])

    # ── настройка глобальная (одна на весь сервис) ──
    async with get_session() as s:
        await repo.set_setting(s, "some_flag", "42")
    async with get_session() as s:
        check("произвольная настройка сохраняется",
              await repo.get_setting(s, "some_flag") == "42")
        check("отсутствующая настройка → default",
              await repo.get_setting(s, "нет_такой", "def") == "def")

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
