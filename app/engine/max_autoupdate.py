# -*- coding: utf-8 -*-
"""АВТООБНОВЛЕНИЕ КЛИЕНТСКОЙ БИБЛИОТЕКИ MAX (просьба владельца 17.08).

Зачем. MAX периодически поднимает минимально допустимую версию приложения и
начинает отбивать вход: «Приложение устарело, пожалуйста, обновитесь»
(client.unsupported-version). Версию шлёт библиотека maxapi-python из своего
зашитого списка — то есть лечится это ТОЛЬКО обновлением библиотеки. 17.08 из-за
этого встали все MAX-номера, и чинилось руками.

Что делает. Раз в сутки (и по требованию) смотрит на PyPI свежую версию
maxapi-python. Если вышла новее установленной — ставит её и говорит владельцу,
что нужен перезапуск, чтобы новая версия подхватилась.

Чего НЕ делает намеренно:
  • не перезапускает процесс сам. Рестарт посреди рассылки рвёт её (боевой
    случай 15.08: «⛔ Рассылку отменили — успели отправить 67 из 114»). Решение
    о моменте перезапуска остаётся за человеком;
  • не трогает ничего, кроме одного пакета — обновлять весь requirements.txt
    в фоне на боевой машине опасно;
  • не откатывается сам: если новая версия окажется хуже, откат — осознанное
    действие человека (`pip install maxapi-python==<старая>`), иначе можно
    зациклиться между двумя версиями.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import sys
import urllib.request

log = logging.getLogger("max_autoupdate")

PACKAGE = "maxapi-python"
PYPI_URL = f"https://pypi.org/pypi/{PACKAGE}/json"
_TIMEOUT = 20


def _parse_version(v: str) -> tuple:
    """'2.4.0' -> (2, 4, 0). Нечисловые хвосты (rc/b) отбрасываем: ставить
    предрелизы на боевую машину сами не хотим."""
    parts = []
    for chunk in str(v).split("."):
        m = re.match(r"^\d+", chunk)
        if not m:
            break
        parts.append(int(m.group(0)))
    return tuple(parts)


def _is_prerelease(v: str) -> bool:
    return bool(re.search(r"[a-zA-Z]", str(v)))


def installed_version() -> str:
    try:
        import importlib.metadata as md
        return md.version(PACKAGE)
    except Exception as e:
        log.debug("версия %s не определяется: %s", PACKAGE, e)
        return ""


def latest_version() -> str:
    """Свежий СТАБИЛЬНЫЙ релиз с PyPI. Пустая строка — не достучались."""
    try:
        with urllib.request.urlopen(PYPI_URL, timeout=_TIMEOUT) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        log.info("PyPI недоступен (%s) — проверку обновления пропускаю", e)
        return ""
    releases = [v for v in (data.get("releases") or {}) if not _is_prerelease(v)]
    if not releases:
        return ""
    return max(releases, key=_parse_version)


def _pip_install(version: str) -> tuple[bool, str]:
    """Ставим КОНКРЕТНУЮ версию, а не `--upgrade`: так в логе видно, что именно
    поставили, и повторный запуск не утащит нас на неожиданный релиз."""
    cmd = [sys.executable, "-m", "pip", "install", "--no-input",
           f"{PACKAGE}=={version}"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except Exception as e:
        return False, f"pip не запустился: {e}"
    if p.returncode != 0:
        tail = (p.stderr or p.stdout or "").strip().splitlines()[-5:]
        return False, "; ".join(tail) or f"pip вернул код {p.returncode}"
    return True, ""


def check_and_update() -> dict:
    """Синхронная проверка+установка. Возвращает словарь с результатом.

    updated=True означает: пакет на диске уже новый, но В ПАМЯТИ работает
    старый — нужен перезапуск процесса.
    """
    cur = installed_version()
    latest = latest_version()
    if not latest:
        return {"checked": False, "installed": cur}
    if not cur:
        return {"checked": True, "installed": "", "latest": latest,
                "updated": False, "error": "не удалось определить установленную версию"}
    if _parse_version(latest) <= _parse_version(cur):
        return {"checked": True, "installed": cur, "latest": latest, "updated": False}

    log.warning("MAX-библиотека устарела: установлена %s, доступна %s — обновляю",
                cur, latest)
    ok, err = _pip_install(latest)
    if not ok:
        log.error("не удалось обновить %s до %s: %s", PACKAGE, latest, err)
        return {"checked": True, "installed": cur, "latest": latest,
                "updated": False, "error": err}
    log.warning("%s обновлён %s -> %s. Требуется перезапуск, чтобы версия "
                "подхватилась в работающем процессе", PACKAGE, cur, latest)
    return {"checked": True, "installed": cur, "latest": latest, "updated": True}


async def check_and_update_async() -> dict:
    """То же, но не блокирует event-loop: pip качает из сети минуты."""
    return await asyncio.to_thread(check_and_update)
