# -*- coding: utf-8 -*-
"""QR-логин Telegram (второй способ входа рядом с кодом).
Запуск: .venv/Scripts/python.exe tests/test_tg_qr.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")

from telethon.errors import SessionPasswordNeededError

from app.engine import telegram_adapter as tg

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


class _FakeSession:
    def save(self):
        return "STRING-SESSION-QR"


class _FakeQr:
    """Сценарий скана задаётся списком: 'timeout' | 'ok' | '2fa'."""
    def __init__(self, script):
        self.script = list(script)
        self.url = "tg://login?token=AAA"
        self.recreated = 0

    async def wait(self, timeout=None):
        step = self.script.pop(0)
        if step == "timeout":
            raise asyncio.TimeoutError()
        if step == "2fa":
            raise SessionPasswordNeededError(None)
        return object()  # User

    async def recreate(self):
        self.recreated += 1
        self.url = f"tg://login?token=NEW{self.recreated}"


class _SentCode:
    phone_code_hash = "hash123"


class _FakeClient:
    def __init__(self, qr):
        self.qr = qr
        self.session = _FakeSession()
        self.signed_in_password = None
        self.authorized = False    # для begin_login (вход по коду)

    async def connect(self):
        pass

    async def qr_login(self):
        return self.qr

    async def is_user_authorized(self):
        return self.authorized

    async def send_code_request(self, phone):
        return _SentCode()

    async def sign_in(self, *a, password=None, **k):
        self.signed_in_password = password
        return object()

    def disconnect(self):
        async def _noop():
            pass
        return _noop()


async def main():
    AID = 777

    # ── Сценарий 1: таймаут токена → свежий QR, затем успешный скан ──
    fake = _FakeClient(_FakeQr(["timeout", "ok"]))
    tg._new_client = lambda proxy="", account_id=0: fake
    res = await tg.begin_qr_login(AID)
    g1 = res.gen
    check("begin: NEED_SCAN + ссылка tg://login",
          res.step == tg.LoginStep.NEED_SCAN and res.qr_url.startswith("tg://login"))
    check("begin вернул поколение (gen)", g1 > 0)
    check("клиент лежит в реестре логинов", AID in tg._LOGINS)

    res = await tg.wait_qr(AID, g1, 1)
    check("таймаут токена → NEED_SCAN со СВЕЖИМ url",
          res.step == tg.LoginStep.NEED_SCAN and res.qr_url == "tg://login?token=NEW1")
    check("recreate реально вызван", fake.qr.recreated == 1)

    res = await tg.wait_qr(AID, g1, 1)
    check("скан → DONE + StringSession",
          res.step == tg.LoginStep.DONE and res.session == "STRING-SESSION-QR")
    check("после DONE реестр очищен", AID not in tg._LOGINS)

    # ── Сценарий 2: скан при включённом облачном пароле → 2FA → вход ──
    fake2 = _FakeClient(_FakeQr(["2fa"]))
    tg._new_client = lambda proxy="", account_id=0: fake2
    res = await tg.begin_qr_login(AID)
    g2 = res.gen
    check("begin (2fa-сценарий): NEED_SCAN", res.step == tg.LoginStep.NEED_SCAN)
    check("поколение выросло", g2 > g1)
    res = await tg.wait_qr(AID, g2, 1)
    check("скан с 2FA → NEED_2FA", res.step == tg.LoginStep.NEED_2FA)
    check("клиент ОСТАЛСЯ в реестре (ждёт пароль)", AID in tg._LOGINS)
    res = await tg.submit_password(AID, "секрет")
    check("облачный пароль через тот же submit_password → DONE",
          res.step == tg.LoginStep.DONE and fake2.signed_in_password == "секрет")

    # ── Сценарий 3: wait_qr без начатого логина ──
    res = await tg.wait_qr(999999, 0, 1)
    check("wait_qr без логина → SUPERSEDED (без ложной ошибки)",
          res.step == tg.LoginStep.SUPERSEDED)

    # ── Сценарий 4: ПЕРЕКЛЮЧЕНИЕ QR→код — старый цикл видит SUPERSEDED ──
    # Запускаем QR (gen A). Потом стартуем НОВЫЙ логин (gen B) — как будто
    # пользователь переключился на код. Старый цикл с gen A НЕ должен трогать
    # новый клиент и не должен слать ошибку.
    fakeA = _FakeClient(_FakeQr(["timeout"]))
    tg._new_client = lambda proxy="", account_id=0: fakeA
    resA = await tg.begin_qr_login(AID)
    genA = resA.gen
    # пользователь переключился на код → begin_login создаёт НОВЫЙ ctx (gen B)
    fakeB = _FakeClient(_FakeQr(["ok"]))
    fakeB.authorized = False
    tg._new_client = lambda proxy="", account_id=0: fakeB
    resB = await tg.begin_login(AID, "+79990000000")
    genB = resB.gen
    check("новый логин получил БОЛЬШЕЕ поколение", genB > genA)
    # старый QR-цикл делает свой wait_qr со СТАРЫМ gen
    old = await tg.wait_qr(AID, genA, 1)
    check("брошенный QR-цикл получает SUPERSEDED, а не ошибку",
          old.step == tg.LoginStep.SUPERSEDED)
    check("клиент нового входа (код) НЕ отключён и остался в реестре",
          AID in tg._LOGINS and tg._LOGINS[AID].gen == genB)

    # ── QR-картинка ──
    from app.tenant.client_bot import _qr_png, _KEEP_STATE
    png = _qr_png("tg://login?token=AAA")
    check("_qr_png отдаёт валидный PNG", png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 100)
    check("tgm: не сбрасывает FSM (иначе выбор способа терял аккаунт)",
          any(p == "tgm:" for p in _KEEP_STATE))

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
