# -*- coding: utf-8 -*-
"""Регрессия: pymax fetch_chats падал на чате с анимоджи (элемент без attributes.url),
из-за чего авто-подбор групп MAX стабильно давал 0 (боевой лог 29.07.2026).
Запуск: .venv/Scripts/python.exe tests/test_max_scrub.py"""
import os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ.setdefault("OWNER_TG_API_ID", "1")
os.environ.setdefault("OWNER_TG_API_HASH", "x")

# импорт применяет монки-патчи pymax (в т.ч. lenient parse_payload_list)
from app.engine.max_adapter import _scrub_attaches, _lenient_parse_payload_list

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


def _animoji_msg(text="привет"):
    return {"sender": 1, "id": "10", "time": 123, "text": text, "type": "TEXT",
            "elements": [{"type": "ANIMOJI", "from": 0, "length": 2,
                          "attributes": {"animojiLottieUrl": "https://x",
                                         "animojiSetId": "1"}}]}


def main():
    from pymax.types.domain.message import Message

    # 1) Историческое репро бага: на pymax 2.1.x анимоджи без `url` валил разбор
    #    (в боевом логе — «ElementAttributes ... url Field required»), из-за чего
    #    fetch_chats возвращал 0 чатов. В pymax 2.1.3 это ИСПРАВЛЕНО в апстриме
    #    («Message parsing no longer fails on unknown attachment types»).
    #    Поэтому проверяем ФАКТ, а не старую поломку: на текущей версии такой
    #    payload обязан разбираться сам, БЕЗ нашего скраба. Если он опять начнёт
    #    падать (регресс в библиотеке) — тест это поймает, а скраб ниже подстрахует.
    try:
        Message.model_validate(_animoji_msg())
        parses_natively = True
        err = ""
    except Exception as e:
        parses_natively = False
        err = str(e)[:120]
    check("анимоджи разбирается штатно (баг закрыт в pymax 2.1.3)" if parses_natively
          else f"РЕГРЕСС: анимоджи снова валит разбор ({err})", parses_natively)

    # 2) После скраба тот же пейлоад парсится, текст цел
    scrubbed = _scrub_attaches(_animoji_msg())
    try:
        m = Message.model_validate(scrubbed)
        check("после скраба Message парсится", m.text == "привет")
    except Exception as e:
        check(f"после скраба Message парсится ({e})", False)

    # 3) Скраб НЕ трогает нормальные элементы с url (ссылки)
    link = {"elements": [{"type": "LINK", "from": 0, "length": 5,
                          "attributes": {"url": "https://ya.ru"}}]}
    _scrub_attaches(link)
    check("элемент с url не тронут",
          link["elements"][0]["attributes"] == {"url": "https://ya.ru"})

    # 4) Скраб достаёт elements и на глубине (lastMessage внутри чата)
    deep = {"chats": [{"id": -1, "lastMessage": _animoji_msg()}]}
    _scrub_attaches(deep)
    check("вложенный lastMessage.elements вычищен",
          "attributes" not in deep["chats"][0]["lastMessage"]["elements"][0])

    # 5) lenient parse_payload_list: один битый чат не валит весь список
    class _FakeFrame:
        payload = {"chats": [
            {"id": 1, "совсем": "мусор"},                       # битый
            _valid_chat(-100, "Самосвалы Москва"),               # валидный
            _valid_chat(-200, "Аренда автокранов"),              # валидный
        ]}
    from pymax.types.domain import Chat
    from pymax.api.chats.enums import ChatPayloadKey
    parsed = _lenient_parse_payload_list(_FakeFrame(), ChatPayloadKey.CHATS, Chat)
    titles = sorted(c.title or "" for c in parsed)
    check("битый чат пропущен, валидные разобраны",
          len(parsed) == 2 and titles == ["Аренда автокранов", "Самосвалы Москва"])

    # 6) патч встал во все модули-потребители pymax
    import pymax.api.chats.service as csvc
    import pymax.api.messages.service as msvc
    import pymax.api.users.service as usvc
    check("parse_payload_list подменён у chats/messages/users",
          csvc.parse_payload_list is _lenient_parse_payload_list
          and msvc.parse_payload_list is _lenient_parse_payload_list
          and usvc.parse_payload_list is _lenient_parse_payload_list)

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    sys.exit(1 if fail else 0)


def _valid_chat(cid, title):
    return {"id": cid, "type": "CHAT", "status": "ACTIVE", "owner": 1,
            "participants": {}, "title": title, "lastEventTime": 1,
            "lastDelayedUpdateTime": 0, "lastFireDelayedErrorTime": 0,
            "created": 1, "newMessages": 0, "participantsCount": 2,
            "cid": 0, "modified": 1}


if __name__ == "__main__":
    main()
