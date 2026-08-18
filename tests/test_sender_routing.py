# -*- coding: utf-8 -*-
"""АТРИБУЦИЯ ПО АВТОРУ ЗАЯВКИ (главный баг: «он мою заявку кидает в твои чаты»).

Раньше «чья заявка» определялось по аккаунту-СЛУШАТЕЛЮ чата-источника: кто бы ни
написал #заявка в общую группу, она приписывалась одному аккаунту и летела в ЕГО
чаты. Теперь считаем по ОТПРАВИТЕЛЮ (sender_uid ↔ Account.self_uid) и рассылаем
от лица того, кто её написал.

Запуск: .venv/Scripts/python.exe tests/test_sender_routing.py"""
import asyncio, os, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from cryptography.fernet import Fernet
os.environ["SAAS_SECRET_KEY"] = Fernet.generate_key().decode("ascii")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{ROOT / 'data' / 'test_sender.db'}"
os.environ["FORWARDER_STATE_DIR"] = str(ROOT / "data" / "_state_test_sender")
os.environ.setdefault("OWNER_TG_API_ID", "1"); os.environ.setdefault("OWNER_TG_API_HASH", "x")
import shutil as _sh
_sh.rmtree(os.environ["FORWARDER_STATE_DIR"], ignore_errors=True)
_p = ROOT / "data" / "test_sender.db"
if _p.exists():
    _p.unlink()

from app.db import init_db, get_session
from app import repo
from app.models import Platform, AccountStatus

ok = fail = 0
def check(name, cond):
    global ok, fail
    if cond: ok += 1; print(f"  [OK] {name}")
    else: fail += 1; print(f"  [FAIL] {name}")


async def _named(name):
    """Хелпер: describe_user должен быть корутиной."""
    return name


class FakeWorker:
    def __init__(self):
        self.started = self._started = True
        self.sent = []
    async def broadcast(self, text, group_ids, delay=(0, 0)):
        self.sent += list(group_ids)
        return {"ok": len(group_ids), "error": 0, "total": len(group_ids)}
    async def list_groups(self):
        return []
    async def stop(self):
        self.started = self._started = False


# ── Часть 1: чистая логика выбора (без БД) ───────────────────────────────────
def test_resolve():
    from app.engine.manager import EngineManager as EM
    accm = {1: 100, 2: 200}            # acc1→менеджер100, acc2→менеджер200
    allowed, note, mgr = EM._resolve_allowed(accm, False, 1)
    check("автор acc1 → только его аккаунты", allowed == {1} and note is None and mgr == 100)
    allowed, note, mgr = EM._resolve_allowed(accm, False, 2)
    check("автор acc2 → только его аккаунты", allowed == {2} and note is None and mgr == 200)
    # у менеджера НЕСКОЛЬКО аккаунтов (MAX+TG) — заявка идёт по всем ЕГО каналам
    allowed, _, _ = EM._resolve_allowed({1: 100, 5: 100, 2: 200}, False, 1)
    check("все каналы одного менеджера в пуле", allowed == {1, 5})
    # автор ИЗВЕСТЕН, но его аккаунт не подключён, менеджеров несколько → в чужие чаты не шлём
    allowed, note, mgr = EM._resolve_allowed(accm, False, None)
    check("неопознанный автор + много менеджеров → drop", allowed is None and note is not None)
    check("в drop-сообщении сказано, что делать", "Подключите аккаунт" in (note or ""))
    # платформа автора НЕ сообщила → прежняя логика по слушателю, а не тишина
    allowed, note, mgr = EM._resolve_allowed(accm, False, None,
                                             sender_known=False, fallback_acc=2)
    check("автор не сообщён → откат к аккаунту-слушателю", allowed == {2} and note is None)
    # автор не опознан, но менеджер ОДИН → однозначно, рассылаем
    allowed, note, mgr = EM._resolve_allowed({1: 100}, False, None)
    check("один менеджер → рассылаем без опознания", allowed is None and note is None and mgr == 100)
    # broadcast_all перекрывает всё
    allowed, note, _ = EM._resolve_allowed(accm, True, None)
    check("broadcast_all=ON → во все чаты даже без опознания", allowed is None and note is None)
    allowed, note, mgr = EM._resolve_allowed(accm, True, 2)
    check("broadcast_all=ON с автором → все чаты, автор для статистики", allowed is None and mgr == 200)
    # аккаунт без менеджера (NULL) — шлём только им, не всем
    allowed, note, mgr = EM._resolve_allowed({1: None, 2: 200}, False, 1)
    check("аккаунт без менеджера → только он сам", allowed == {1} and note is None)


# ── Часть 2: сквозной прогон движка на БД ────────────────────────────────────
async def main():
    test_resolve()
    await init_db()
    from app.engine.manager import ENGINE
    async with get_session() as s:
        t = await repo.create_tenant(s, owner_tg_id=100, company_name="Контора")
        tid = t.id
        await repo.activate_subscription(s, tid, days=30)
        await repo.set_send_target(s, tid, 0)   # без лимита — считаем охват честно
        # Дима (tg=100) и Илюха (tg=200), у каждого свой аккаунт и свои чаты
        accD = await repo.add_account(s, tid, Platform.telegram, "+70000000001",
                                      is_source=True, manager_tg_id=100)
        accI = await repo.add_account(s, tid, Platform.telegram, "+70000000002",
                                      manager_tg_id=200)
        await repo.set_account_status(s, accD.id, AccountStatus.active)
        await repo.set_account_status(s, accI.id, AccountStatus.active)
        D, I = accD.id, accI.id
        # свои uid в мессенджере (их движок узнаёт при старте воркера)
        await repo.set_account_self_uid(s, D, "uidDima")
        await repo.set_account_self_uid(s, I, "uidIlya")
        for i in range(2):
            await repo.add_group(s, tid, Platform.telegram, f"-D{i}", f"чат Димы {i}", account_id=D)
        for i in range(2):
            await repo.add_group(s, tid, Platform.telegram, f"-I{i}", f"чат Илюхи {i}", account_id=I)

    async with get_session() as s:
        check("self_uid сохранился", await repo.account_by_self_uid(s, tid, "uidDima") == D)
        check("чужой uid не находится", await repo.account_by_self_uid(s, tid, "uidНикто") is None)
        check("self_uid ищется в рамках платформы",
              await repo.account_by_self_uid(s, tid, "uidIlya", platform=Platform.telegram) == I)

    fwD, fwI = FakeWorker(), FakeWorker()
    ENGINE._tg_workers[D] = fwD; ENGINE._acc_tenant[D] = tid
    ENGINE._tg_workers[I] = fwI; ENGINE._acc_tenant[I] = tid
    reports = []
    async def _fake_report(tenant_id, text):
        reports.append(text)
    ENGINE._send_plain_report = _fake_report

    async def run(mid, sender_uid, text=None):
        fwD.sent.clear(); fwI.sent.clear(); reports.clear()
        ENGINE._recent_msgs.clear(); ENGINE._req_chats.clear(); ENGINE._cursors.clear()
        ENGINE._last_dispatch = None
        txt = text or f"#заявка нужен экскаватор {mid} на завтра 89261112233"
        # ВАЖНО: слушает всегда аккаунт Димы (D) — как в бою один чат-источник,
        # но автор сообщения разный.
        await ENGINE.handle_request(tid, chat_id=-1, message_id=mid, text=txt,
                                    source_account_id=D, sender_uid=sender_uid)
        if ENGINE._last_dispatch:
            await ENGINE._last_dispatch
        return set(fwD.sent), set(fwI.sent)

    # ГЛАВНЫЙ СЦЕНАРИЙ: пишет Илюха → летит ТОЛЬКО в чаты Илюхи, хотя слушает акк Димы
    d, i = await run(1, "uidIlya")
    check("заявка Илюхи ушла в ЕГО чаты", i == {"-I0", "-I1"})
    check("заявка Илюхи НЕ ушла в чаты Димы (главный баг)", d == set())

    # Обратный: пишет Дима → только чаты Димы
    d, i = await run(2, "uidDima")
    check("заявка Димы ушла в ЕГО чаты", d == {"-D0", "-D1"})
    check("заявка Димы не ушла к Илюхе", i == set())

    # Автор без подключённого аккаунта → не рассылаем никуда + внятное объяснение
    d, i = await run(3, "uidЧужой")
    check("неопознанный автор — ничего не разослано", d == set() and i == set())
    check("в чат отчётов ушло объяснение", reports and "не подключён" in reports[0].lower())
    check("объяснение подсказывает решение", reports and "Подключите аккаунт" in reports[0])
    # ИМЯ автора в отчёте: владелец должен видеть, ЧЕЙ аккаунт подключать
    fwD.describe_user = lambda uid: _named("Анар Илюха Спецтехника")
    d, i = await run(31, "uidЧужой")
    check("в отчёте названо ИМЯ автора", reports and "Анар Илюха Спецтехника" in reports[0])
    del fwD.describe_user
    # Сбой определения имени не должен ломать отчёт
    async def _boom(uid): raise RuntimeError("нет связи")
    fwD.describe_user = _boom
    d, i = await run(32, "uidЧужой")
    check("сбой определения имени не ломает отчёт", reports and "Подключите аккаунт" in reports[0])
    del fwD.describe_user

    # Заявка без sender_uid — платформа автора НЕ сообщила (WhatsApp / старые события).
    # Ронять такую заявку нельзя (рассылка тихо умрёт), поэтому работает ПРЕЖНЯЯ
    # логика: атрибуция по аккаунту-слушателю (здесь — D). Это не тот случай, на
    # который жаловался заказчик: в MAX/Telegram отправитель приходит всегда.
    d, i = await run(4, None)
    check("автор не сообщён → откат к прежней логике (слушатель), не тишина",
          d == {"-D0", "-D1"} and i == set())

    # broadcast_all=ON → летит во ВСЕ чаты независимо от автора
    async with get_session() as s:
        await repo.set_broadcast_all(s, tid, True)
    d, i = await run(5, "uidIlya")
    check("broadcast_all=ON: заявка Илюхи ушла во все чаты", d == {"-D0", "-D1"} and i == {"-I0", "-I1"})
    async with get_session() as s:
        await repo.set_broadcast_all(s, tid, False)

    # Заявка НЕ «сгорает» при drop: после подключения аккаунта её можно прислать заново
    d, i = await run(6, "uidЧужой")
    check("drop не помечает сообщение разосланным", d == set() and i == set())
    async with get_session() as s:
        acc_new = await repo.add_account(s, tid, Platform.telegram, "+70000000003",
                                         manager_tg_id=300)
        await repo.set_account_status(s, acc_new.id, AccountStatus.active)
        await repo.set_account_self_uid(s, acc_new.id, "uidЧужой")
        N = acc_new.id
        await repo.add_group(s, tid, Platform.telegram, "-N0", "чат новичка", account_id=N)
    fwN = FakeWorker()
    ENGINE._tg_workers[N] = fwN; ENGINE._acc_tenant[N] = tid
    fwN.sent.clear()
    await run(6, "uidЧужой")   # ТОТ ЖЕ msg_id, что упал в drop
    check("после подключения та же заявка ушла в чаты автора", set(fwN.sent) == {"-N0"})

    # Аккаунт автора ПОДКЛЮЧЁН, но его воркер не в сети → не тишина, а объяснение
    ENGINE._tg_workers.pop(I, None)          # Илюха «отвалился»
    d, _ = await run(7, "uidIlya")
    check("автор офлайн — ничего не ушло", d == set())
    check("автор офлайн — сказано переподключить",
          any("не в сети" in r for r in reports))
    ENGINE._tg_workers[I] = fwI              # вернули на место

    # Аккаунт автора в сети, но БЕЗ групп → подсказка про подбор групп
    async with get_session() as s:
        acc_e = await repo.add_account(s, tid, Platform.telegram, "+70000000004",
                                       manager_tg_id=400)
        await repo.set_account_status(s, acc_e.id, AccountStatus.active)
        await repo.set_account_self_uid(s, acc_e.id, "uidПустой")
        E = acc_e.id
    fwE = FakeWorker()
    ENGINE._tg_workers[E] = fwE; ENGINE._acc_tenant[E] = tid
    await run(8, "uidПустой")
    check("автор без групп — подсказка про подбор групп",
          any("нет подходящих групп" in r for r in reports))

    print(f"\nИТОГ: OK={ok} FAIL={fail}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
