# -*- coding: utf-8 -*-
"""Вход в MAX: обмен токена, когда MAX отвечает без профиля, и человеческие
сообщения об ошибках.

Боевой случай 29.07: при подключении номера +7903… MAX на LOGIN вернул только токен,
pydantic упал, и клиент увидел в боте «1 validation error for LoginResponse».
Запуск: .venv/Scripts/python.exe tests/test_max_login.py
"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")

from app.engine import max_adapter as MA

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


# ── заглушки вокруг патча: проверяем НАШУ логику, а не сериализацию pymax ──
class _Frame:
    def __init__(self, payload):
        self.payload = payload


class _FakeSyncPayload:
    @classmethod
    def from_sync_state(cls, **kw):
        obj = cls()
        obj._kw = kw
        return obj

    def to_payload(self):
        return {}


class _Store:
    def __init__(self):
        self.updates = []

    async def update_token(self, old, new):
        self.updates.append((old, new))


class _Session:
    def __init__(self, token):
        self.token = token
        self.sync = None
        # 2.4.0: device_id берут из сессии (с откатом на config.device.device_id)
        self.device_id = "sess-dev-1"


class _UserAgent:
    """С 2.4.0 патч читает у user_agent конкретные поля (версию и арх.) —
    раньше хватало строки-заглушки."""
    app_version = "26.25.0"
    arch = "arm64-v8a"


class _Config:
    class sync:
        @staticmethod
        def resolve(s):
            return s
    class device:
        user_agent = _UserAgent()
        mt_instance_id = "mt"
        device_id = "dev-1"
    # 2.4.0: уходит в SyncPayload.from_sync_state(interactive=...)
    interactive = True


class _Api:
    """Заглушка набора сервисов: bind_api_model в 2.4.0 раздаёт их разобранным
    моделям (app.api.messages / chats / users)."""
    messages = object()
    chats = object()
    users = object()


class _Handshake:
    """Ответ рукопожатия. В 2.4.0 из него берут calls_seed для анти-бот
    отпечатка (chat_cache_fingerprint) — без него MAX клиента не пускает."""
    calls_seed = 12345


class _FingerprintGen:
    def __init__(self):
        self.calls = []

    def generate_fingerprint(self, version, device_id, calls_seed, arch):
        self.calls.append({"version": version, "device_id": device_id,
                           "calls_seed": calls_seed, "arch": arch})
        return "ccf-" + str(calls_seed)


class _App:
    def __init__(self, responses):
        self.session = _Session("СТАРЫЙ-ТОКЕН")
        self.config = _Config()
        self.store = _Store()
        self._responses = list(responses)
        self.sent_tokens = []
        # ── новое в maxapi-python 2.4.0 ──
        self.handshake_response = _Handshake()
        self.fingerprint_generator = _FingerprintGen()
        # bind_api_model привязывает разобранные модели к сервисам клиента
        # (чтобы у объектов работали методы вроде reply/download). Нам важен
        # только сам факт успешной привязки, поэтому подсовываем заглушки.
        self.api = _Api()

    async def invoke(self, opcode, payload):
        self.sent_tokens.append(self.session.token)
        return _Frame(self._responses.pop(0))


class _Svc:
    """Похоже на pymax AuthService: только то, что трогает патч."""
    def __init__(self, responses):
        self.app = _App(responses)
        self.updated_with = None

    async def _update_session(self, login_response):
        self.updated_with = login_response


def _profile_payload(token="ПОЛНЫЙ-ТОКЕН"):
    return {"token": token,
            "profile": {"contact": {"id": 777, "names": [], "phone": "79030000000"}},
            "chats": [], "messages": {}, "contacts": []}


async def main():
    real_sync_payload = MA._max_svc.SyncPayload
    MA._max_svc.SyncPayload = _FakeSyncPayload
    try:
        # ── 1. Боевой сценарий: сначала только токен, потом полный ответ ──
        svc = _Svc([{"token": "НОВЫЙ-ТОКЕН"}, _profile_payload("НОВЫЙ-ТОКЕН")])
        res = await MA._patched_mobile_login(svc)
        check("вход завершился успешно, профиль получен", res.profile.contact.id == 777)
        check("MAX опрошен ДВАЖДЫ (обмен токена + повторный вход)",
              len(svc.app.sent_tokens) == 2)
        check("второй заход идёт уже с НОВЫМ токеном",
              svc.app.sent_tokens == ["СТАРЫЙ-ТОКЕН", "НОВЫЙ-ТОКЕН"])
        check("новый токен сохранён в хранилище сессий",
              svc.app.store.updates == [("СТАРЫЙ-ТОКЕН", "НОВЫЙ-ТОКЕН")])
        check("сессия обновлена после входа", svc.updated_with is res)

        # ── 2. Нормальный вход с первого раза — лишних запросов быть не должно ──
        svc = _Svc([_profile_payload()])
        res = await MA._patched_mobile_login(svc)
        check("полный ответ сразу → один запрос", len(svc.app.sent_tokens) == 1)
        check("токен не переписывался зря", svc.app.store.updates == [])

        # ── 3. Ответ вообще без токена (старый баг): подставляем свой ──
        svc = _Svc([{"profile": {"contact": {"id": 5, "names": [], "phone": "7"}}}])
        res = await MA._patched_mobile_login(svc)
        check("ответ без токена не валит вход", res.token == "СТАРЫЙ-ТОКЕН")

        # ── 4. MAX упорно не отдаёт профиль: ровно 3 попытки, без зависания ──
        # ⚠️ ИЗМЕНЕНО 17.08 вместе с переходом на maxapi-python 2.4.0.
        # Раньше здесь проверялось, что после трёх попыток вход ПАДАЕТ: модель
        # LoginResponse требовала profile, и pydantic валился с «1 validation
        # error for LoginResponse / profile / Field required» — ровно та ошибка,
        # ради которой и написан патч с обменом токена. В 2.4.0 profile стал
        # необязательным, поэтому падения больше нет: вход возвращает ответ без
        # профиля. Важное для нас поведение сохранилось и проверяется здесь —
        # попыток РОВНО три (не бесконечный цикл) и функция не виснет.
        svc = _Svc([{"token": "T1"}, {"token": "T2"}, {"token": "T3"}])
        res4 = await asyncio.wait_for(MA._patched_mobile_login(svc), timeout=30)
        check("сделано ровно 3 попытки (без бесконечного цикла)",
              len(svc.app.sent_tokens) == 3)
        check("вход завершился, а не завис", res4 is not None)
        check("профиля в ответе так и нет — и это больше не роняет вход "
              "(в 2.4.0 поле стало необязательным)",
              getattr(res4, "profile", None) is None)
        check("токен обменивался на каждом заходе",
              svc.app.sent_tokens == ["СТАРЫЙ-ТОКЕН", "T1", "T2"])
        # Человеческий перевод старой pydantic-ошибки всё равно нужен: её всё
        # ещё может прислать другая ветка (или откат библиотеки на 2.3.x).
        check("ошибка про отсутствующий профиль переводится на человеческий",
              "профиль" in MA.humanize_error(
                  "1 validation error for LoginResponse\\nprofile\\n"
                  "  Field required [type=missing]").lower())

        # ── 5. Человеческие сообщения ──
        h = MA.humanize_error
        check("сырой pydantic не показывается человеку",
              "validation error" not in h("1 validation error for LoginResponse\nprofile\n"
                                          "  Field required [type=missing]").lower())
        check("подсказка «повторить через минуту» есть",
              "минуту" in h("1 validation error for LoginResponse profile Field required"))
        check("обрыв связи объяснён по-человечески",
              "связ" in h("Connection to api.oneme.ru timed out").lower())
        check("пустая ошибка не даёт пустое сообщение", len(h("")) > 10)
        check("короткая понятная ошибка передаётся как есть",
              h("Номер заблокирован") == "Номер заблокирован")
        check("длинная простыня обрезается", len(h("х" * 500)) < 260)
    finally:
        MA._max_svc.SyncPayload = real_sync_payload

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    asyncio.run(main())
