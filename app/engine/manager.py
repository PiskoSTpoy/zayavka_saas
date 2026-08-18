# -*- coding: utf-8 -*-
"""
Менеджер движка рассылки (мультитенант).

На каждый активный аккаунт-рассыльщик поднимает воркер. Когда в чате-источнике
появляется заявка — воркер зовёт handle_request(), который:
  1) грузит категории и группы тенанта из БД;
  2) маршрутизирует (app.engine.routing);
  3) рассылает по выбранным группам каждого канала (Telegram, MAX), с дедупом
     между каналами (одна заявка не уходит в одну группу дважды) и паузами.

Каналы: Telegram (telegram_adapter) и MAX (max_adapter) — боевые. WhatsApp
(Node/Baileys) подключается воркером с тем же интерфейсом broadcast/list_groups.
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import hashlib
import json
import logging
import os
import random
import re
import time

from app import config, repo
from app.db import get_session
from app.models import Account, AccountStatus, Platform
from app.engine import routing
from app.engine.telegram_adapter import TelegramWorker
from app.engine import max_adapter
from app.engine import wa_adapter

log = logging.getLogger("engine")


def _html(v) -> str:
    """Экранировать текст от мессенджера для отчётов с parse_mode=HTML."""
    return (str(v or "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


# ------------------- безопасная вариация текста между пачками ----------------
# Просьба 15.08 (после разбора риска бана): в 18-22 разных чата за один прогон
# уходит ДОСЛОВНО одинаковый текст заявки — «Идентичные сообщения / нечеловеческие
# интервалы» был назван одним из сигналов, которые не смягчает существующий
# рандомный пейсинг (тот прячет только тайминг, не контент).
#
# Текст заявки — СВОБОДНЫЙ, набранный человеком (routing.strip_tags просто
# убирает служебные теги, не переписывает содержание). Слепая синонимизация
# произвольного текста регэкспом — риск для смысла: неправильный род/число
# сломает грамматику, а задеть категорию техники или телефон вообще нельзя.
# Поэтому НЕ делаем общий NLP-рерайт — берём ЕДИНСТВЕННУЮ замену, безопасную
# при ЛЮБОМ существительном дальше по тексту:
#   «нужен/нужна» (согласуется по РОДУ — экскаватор/техника/сани) → «требуется»
#   «нужны»       (согласуется по ЧИСЛУ)                          → «требуются»
# «Требуется/требуются» в русском НЕ склоняется по роду вообще, только по
# числу — а число видно прямо в исходном слове. Значит замена корректна для
# любого рода, никакого разбора существительного не требуется.
_NEED_WORD_RE = re.compile(r"\b(Нужен|нужен|Нужна|нужна|Нужны|нужны)\b")
# Меняем не каждую пачку — иначе ВСЕ пачки получат «Требуется» одинаково, и это
# просто другая константа вместо разнообразия. Вероятность подобрана так, чтобы
# при типичных 4-5 пачках на заявку почти всегда была хотя бы одна отличающаяся.
TEXT_VARY_PROB = 0.5


def _vary_broadcast_text(text: str) -> str:
    """Вернуть ВАРИАНТ текста для одной пачки (может быть тот же текст без
    изменений — вызывающий сам решает, звать ли эту функцию, по TEXT_VARY_PROB).
    Меняет только ПЕРВОЕ вхождение — предсказуемый, ограниченный по объёму
    эффект, а не полная переработка сообщения."""
    def repl(m: re.Match) -> str:
        w = m.group(0)
        base = "требуются" if w.lower() == "нужны" else "требуется"
        return base.capitalize() if w[0].isupper() else base
    return _NEED_WORD_RE.sub(repl, text, count=1)


# ------------------- хаотичный темп между пачками (просьба 15.08) ------------
# Раньше внутри пачки ВСЕГДА была одна и та же задержка (1, 3)с — то есть
# «быстро» было одним и тем же диапазоном на каждой заявке и каждой пачке.
# Живая жалоба клиента: «5 штук уходят в один миг», «нужно, чтобы в этой пачке
# было 5-10 сек, в следующий раз 3-5, потом 7-12» — ритм должен ПЛАВАТЬ, а не
# быть одной и той же константой. Секунды (не мс) — как остальные delay-кортежи.
# Цифры — ИЗ ПРОСЬБЫ КЛИЕНТА дословно («например 5-10 сек, в след раз 3-5,
# в след раз 7-12»), а не выдуманные. Первая версия правки брала (1,3)…(4,7) —
# это было БЫСТРЕЕ, чем просил человек, и ниже прежнего порога WhatsApp-воркера
# (тот держал жёсткие 5-15с). То есть правка «сделать ритм человечнее» на деле
# ускоряла рассылку и ослабляла анти-бан — прямо в те дни, когда клиенту уже
# прилетело предупреждение. Ниже — то, что просили: минимум 3с, максимум 12с.
IN_BATCH_PROFILES = [(5, 10), (3, 5), (7, 12), (4, 8), (6, 11)]
# Пауза МЕЖДУ пачками — тоже не идеально ровное число каждый раз (ждать секунда
# в секунду — само по себе роботный паттерн), а разброс ±25% вокруг настроенного
# в кабинете значения.
PAUSE_JITTER = 0.25
# Задержка старта КАЖДОГО СЛЕДУЮЩЕГО номера в одной заявке (секунды). Нужна
# против сетевого признака: несколько сессий одной конторы живут на одном IP, и
# синхронный старт всех разом виден как ферма независимо от того, насколько
# по-человечески расставлены паузы внутри каждой рассылки.
ACCOUNT_STAGGER = (2, 12)

# Кол-во групп-получателей на одну заявку (на канал) — случайно в диапазоне, как
# wa_count_min/max в Арконе. MAX/TG с маленьким пулом отдадут все свои группы.
WA_COUNT_MIN = 18
WA_COUNT_MAX = 22
# Пауза между отправками MAX (как max_send_delay_min/max в Арконе).
MAX_DELAY = (8, 25)  # анти-детект: человеческий разброс пауз между чатами
# Час, после которого раз в сутки уходит рейтинг активности групп в чат-отчётов.
DAILY_REPORT_HOUR = 22
# Час, после которого владельцу СЕРВИСА уходит дайджест контактов с кнопкой
# «Разослать». Отдельно от DAILY_REPORT_HOUR (просьба 13.08: «можно начать ближе
# к 7 вечера»): в 22:00 человек уже не сидит за перепиской, а холодное сообщение
# в 19 читают в тот же вечер и отвечают. Дайджест ничего не отправляет сам —
# он только показывает выгрузку и ждёт нажатия.
LEAD_DIGEST_HOUR = 19
# Окно дедупа: одну и ту же заявку не рассылаем повторно в течение 5 минут (как Аркона).
DUP_WINDOW_SEC = 300
# Двойная доставка (MAX/мессенджер шлёт одно сообщение 2 события за секунды) —
# режем в узком окне. Осознанный повтор заявки (позже) НЕ блокируем целиком, а
# рассылаем в ДРУГИЕ чаты (чат-уровневый дедуп ниже).
DOUBLE_DELIVERY_SEC = 25
# Сколько живёт непотверждённый план рассылки (просьба 04.08: превью «N профильных,
# M общих» перед отправкой). Не подтвердили за это время — план протухает: группы
# могли отвалиться, курсоры ротации уйти вперёд, тайминг перестал быть актуальным.
PLAN_TTL_SEC = 600
# Чат-уровневый дедуп: одна и та же заявка не попадает в ОДИН чат дважды в течение
# этого окна — даже если её раскидывают 2-3 менеджера (заявка расходится по РАЗНЫМ
# чатам, а не дублируется). Окно ~6 часов (заявки живут в пределах смены/дня).
REQ_CHATS_WINDOW = 6 * 3600
# Каталог состояния движка (курсоры ротации, дедуп). Переопределяется переменной
# FORWARDER_STATE_DIR — тесты берут свой каталог, чтобы не делить состояние с боевым.
# Путь считаем от КОРНЯ ПРОЕКТА, а не от cwd: при запуске из другой папки (планировщик,
# автозагрузка, сервис) движок создавал бы пустые dedup.json/cursors.json рядом и
# «забывал» разосланные заявки — то есть рассылал их повторно.
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_STATE_DIR = os.environ.get("FORWARDER_STATE_DIR") or os.path.join(_PROJECT_ROOT, "data")
# Файл round-robin курсоров (позиция по каждому пулу) — переживает рестарт.
_CURSORS_FILE = os.path.join(_STATE_DIR, "cursors.json")
# Файл дедупа заявок. ОБЯЗАТЕЛЕН: при рестарте мессенджеры до-доставляют недавние
# сообщения (Telethon catch-up, pymax «Got difference»), и без сохранённого дедупа
# та же заявка уходит в сотни групп ВТОРОЙ раз. В Арконе это dedup.json.
_DEDUP_FILE = os.path.join(_STATE_DIR, "dedup.json")
# Долгий реестр УЖЕ РАЗОСЛАННЫХ сообщений источника — против повторной рассылки при
# правке. Короткий дедуп на 5 минут закрывает двойную доставку, но правку через час
# (диспетчер закрыл заявку и дописал «ЗАКРЫТО») не ловит — партнёрам уходил тот же
# текст второй раз ещё в 20+ групп.
_SENT_MSGS_FILE = os.path.join(_STATE_DIR, "sent_msgs.json")
_SENT_MSGS_WINDOW_SEC = 48 * 3600
# Пульс для сторожа: он убивает процесс, если метка старше 3 минут.
_HEARTBEAT_FILE = os.path.join(_STATE_DIR, "heartbeat.txt")
# Просьба 05.08: «уведомление, что аккаунт ломается» реально бесило владельца не
# само по себе, а потому что дублировалось на КАЖДОМ рестарте движка — «отключился
# WA/#79152318888» прилетало по 3-4 раза за час, хотя аккаунт как был сломан, так и
# оставался (просто ждал ручной переподвязки). Причина: _wa_notified/_max_notified
# были обычными in-memory set() — при 30+ рестартах за день (активная разработка)
# каждый рестарт обнулял «уже предупредили» и слал ту же новость заново. Файл —
# ПЕРЕЖИВАЕТ рестарт: одно и то же событие не повторяется чаще раза в сутки.
_NOTIFY_STATE_FILE = os.path.join(_STATE_DIR, "notify_state.json")
_NOTIFY_COOLDOWN_SEC = 24 * 3600

# Порог «застрял» для WA-аккаунта, который САМ фоново реконнектит (не dormant) —
# 06.08: убрали терминальную капитуляцию на badSession/connectionReplaced/
# forbidden (см. worker.js) — Baileys отдаёт badSession(500) ДЕФОЛТОМ для любой
# нераспознанной ошибки, а не только для реально битой сессии, так что такие
# аккаунты теперь НИКОГДА не сдаются сами. Правильно для подавляющего
# большинства случаев, но если это ВСЁ ЖЕ редкий genuine-мёртвый номер, владелец
# должен узнать — не молчать вечно, просто НЕ снимая аккаунт с рассылки (см.
# _wa_health_check: worker.js продолжает пробовать сам).
_WA_STUCK_SEC = 20 * 60


def write_heartbeat() -> None:
    """Отметить, что процесс жив.

    Вызывается и при старте процесса, и в цикле. Почему при старте: пульс писался
    ТОЛЬКО из цикла, причём после первой 30-секундной паузы, а сам цикл поднимался
    внутри start_tenant. Между запуском процесса и первой записью получалось слепое
    окно ~35 секунд со СТАРОЙ меткой от прошлого запуска — тик сторожа, попавший в
    это окно, убивал совершенно здоровый, только что стартовавший форвардер.
    """
    try:
        os.makedirs(_STATE_DIR, exist_ok=True)
        with open(_HEARTBEAT_FILE, "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
    except Exception:
        pass


class EngineManager:
    # Пауза (сек, диапазон) между холодными ЛИЧНЫМИ сообщениями лидам. Держим
    # константой класса, а не числом в коде: тест обязан прогонять пайплайн
    # целиком, а не «почти целиком, без пауз» — иначе он не проверяет то, что
    # реально выполняется в бою.
    LEAD_DM_PAUSE = (30, 90)

    def __init__(self):
        self._tg_workers: dict[int, TelegramWorker] = {}
        self._max_workers: dict[int, max_adapter.MaxAccount] = {}
        self._max_logins: dict[int, max_adapter.MaxAccount] = {}   # логин в процессе
        self._wa_workers: dict[int, wa_adapter.WaAccount] = {}
        self._wa_phone: dict[int, str] = {}   # account_id -> phone (дедуп WA по номеру)
        # WA-аккаунты, которые не поднялись (мёртвый номер / занят в другом кабинете):
        # самолечение их БОЛЬШЕ НЕ будит каждые 5 мин (иначе пуши «синхронизация»
        # без конца). Снимается, только когда пользователь ЯВНО переподключает номер.
        self._wa_dormant: set = set()
        # account_id -> unix-время, с которого аккаунт непрерывно НЕ connected, но
        # ещё НЕ dormant (сам фоново реконнектит — 06.08: включая бывшие
        # «терминальные» коды badSession/connectionReplaced/forbidden, см.
        # worker.js). Нужно, чтобы владелец узнал о ЗАСТРЯВШЕМ аккаунте, даже если
        # worker.js никогда не сдастся сам (см. _wa_health_check, WA_STUCK_SEC).
        self._wa_disconnected_since: dict[int, float] = {}
        # Просьба 05.08: раньше «отключился WA/MAX, переподключите» дублировалось
        # на каждом рестарте движка (self._notify_state ниже — ЕДИНЫЙ персистентный
        # журнал «кому/когда уже слали», переживает рестарт, кулдаун 24ч на одно и
        # то же событие). Снимается методом _clear_notify при успешном переподключении.
        self._notify_state: dict[str, float] = self._load_notify_state()
        # MAX: сколько раз ПОДРЯД (на разных проходах самолечения) не удалось
        # start_existing() — счётчик, а не bool, чтобы не слать пуш на первый же
        # транзитный обрыв (сеть/семафор), только на устойчивый отказ (протухшая
        # сессия FAIL_LOGIN_TOKEN и т.п.), который сам себя не чинит.
        self._max_fail_count: dict[int, int] = {}
        # account_id -> tenant_id (для любого канала)
        self._acc_tenant: dict[int, int] = {}
        # дедуп двойной доставки: ключ -> ts (id ИЛИ хэш текста, как is_duplicate в оригинале).
        # Загружается с диска, чтобы пережить рестарт (иначе повторная рассылка!).
        self._recent_msgs: dict[tuple, float] = self._load_dedup()
        # Чат-уровневый дедуп заявки: {(tenant, text_hash): {chat_id: ts}} — в какие
        # чаты заявка уже ушла (чтобы не слать её туда повторно / другим менеджером).
        self._req_chats: dict[tuple, dict] = {}
        self._dedup_dirty = False
        self._sent_msgs: dict[str, float] = self._load_sent_msgs()
        # round-robin курсоры по пулам {"<tenant>:<platform>:profile|common": pos}
        self._cursors: dict = self._load_cursors()
        # живые фоновые задачи рассылки (держим ссылку, чтобы GC не убил их на полпути)
        self._bg_tasks: set = set()
        self._last_dispatch = None  # ссылка на последнюю задачу рассылки (для тестов)
        self._autoimport_running: set = set()  # (tenant, platform) с активным авто-подбором
        # (tenant, platform, account) — авто-подбор с догоном ПРОШЁЛ хотя бы раз
        # за жизнь процесса (даже если групп не нашлось). Без этого heartbeat_loop
        # каждые 5 минут заново гонял бы весь догон (до 27 мин у WhatsApp) и слал
        # владельцу «не нашлось» по кругу для аккаунта, у которого групп реально
        # нет. Явный fresh=True (человек только что подключился) обходит гард.
        self._autoimport_done: set = set()
        # account_id, по которым человек ТОЛЬКО ЧТО прошёл логин в кабинете.
        # Нужен для Telegram: его логин зовёт auto_import через start_tenant, куда
        # флаг fresh не пробрасывается (см. auto_import_on_connect).
        self._fresh_logins: set = set()
        # Буфер активности чатов между сбросами в БД: {(tenant, platform): {chat_id: n}}.
        # В памяти живёт только НЕСБРОШЕННАЯ дельта (секунды); сам рейтинг — в БД.
        self._activity_buf: dict = {}
        self._activity_task = None   # фоновый цикл: сброс активности + дневной анализ
        self._heartbeat_task = None  # пульс + самоподъём упавших каналов
        self._wa_incoming_task = None  # быстрый опрос заявок из WhatsApp-источника
        self._sub_warned: dict = {}  # tenant -> дата последнего предупреждения о подписке
        # tenant -> async sender(tg_id, text): как написать человеку В БОТ.
        # Регистрирует клиентский бот при старте; через это уходят все отчёты.
        self._dm_senders: dict = {}
        # ЗАПАСНОЙ sender единого бота — для контор без собственного кабинет-бота.
        # См. set_uni_sender: без него такая контора немая, причём молча.
        self._uni_sender = None
        # Замки на аккаунт: две заявки подряд не должны слать ОДНИМ аккаунтом
        # одновременно — иначе паузы анти-бана перекрываются и лимиты мессенджера
        # ловятся мгновенно (аккаунт улетает в бан).
        self._acc_locks: dict = {}
        # Ручная отмена рассылки кнопкой в боте: dispatch_id -> (tenant_id, Task).
        # dispatch_id — просто счётчик, не нужно переживать рестарт (после
        # рестарта старых кнопок уже не будет — сообщения с ними в истории чата).
        self._dispatch_seq = 0
        self._active_dispatches: dict[str, tuple] = {}
        # Предварительное подтверждение перед рассылкой (просьба 04.08): план
        # посчитан (профильные/общие группы), но реально не разослан, пока
        # владелец не нажмёт «Разослать». plan_id -> {..}, живёт PLAN_TTL_SEC.
        self._plan_seq = 0
        self._pending_plans: dict[str, dict] = {}
        # Уже подтверждённые планы: plan_id -> когда. Нужны, чтобы отличить
        # «нажали второй раз, рассылка идёт» от «предпросмотр протух» — иначе
        # человеку говорят «пришлите заявку заново», и он шлёт дубль.
        self._confirmed_plans: dict[str, float] = {}
        # dispatch_id -> {"total": N, "delivered": 0, "by_ch": {ch: [ok, total]}} —
        # обновляется ПО ХОДУ рассылки (после каждой отправленной пачки), чтобы при
        # отмене можно было честно сказать «успели отправить X из Y», а не «0 из Y».
        self._dispatch_progress: dict[str, dict] = {}
        # dispatch_id'ы, которые погасил ЧЕЛОВЕК кнопкой «🛑 Отменить рассылку».
        # Отличать их от отмены при остановке движка обязательно: обе приходят в
        # задачу одним и тем же CancelledError, но означают ПРОТИВОПОЛОЖНОЕ.
        # 13.08 деплой в 15:22 оборвал живую рассылку на 67 из 114 групп, и код
        # отработал как «владелец передумал»: попытался ОТОЗВАТЬ уже доставленное
        # и удалил заявку из 12 telegram-групп, а клиенту написал «рассылку
        # отменили» — тот пришёл спрашивать, кто отменял.
        self._owner_cancelled: set[str] = set()

    def _spawn(self, coro):
        """Запустить фоновую задачу рассылки, не давая GC её собрать.

        Исключение внутри задачи раньше проглатывалось молча (в колбэке был только
        discard) — рассылка могла тихо не состояться, и в логе не было НИЧЕГО.
        Теперь любую аварию логируем."""
        t = asyncio.create_task(coro)
        self._bg_tasks.add(t)

        def _done(task: asyncio.Task):
            self._bg_tasks.discard(task)
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                log.exception("фоновая задача движка упала: %s", exc, exc_info=exc)

        t.add_done_callback(_done)
        self._last_dispatch = t
        return t

    # --------------------------- курсоры ротации -----------------------------
    def _load_cursors(self) -> dict:
        try:
            with open(_CURSORS_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_cursors(self) -> None:
        try:
            os.makedirs(os.path.dirname(_CURSORS_FILE), exist_ok=True)
            with open(_CURSORS_FILE, "w", encoding="utf-8") as f:
                json.dump(self._cursors, f)
        except Exception as e:
            # молчать нельзя: если позиции ротации перестали сохраняться (нет места,
            # права на папку), после рестарта заявки снова пойдут в те же группы,
            # а хвост пула перестанет получать рассылку
            log.warning("не удалось сохранить позиции ротации: %s", e)

    # --------------------------- дедуп на диске ------------------------------
    def _load_dedup(self) -> dict:
        """Поднять дедуп с диска. Ключ (tenant, kind, value) сериализуем как строку."""
        try:
            with open(_DEDUP_FILE, encoding="utf-8") as f:
                raw = json.load(f)
            now = time.time()
            out = {}
            for k, ts in raw.items():
                if now - float(ts) >= DUP_WINDOW_SEC:
                    continue  # протухшее не поднимаем
                parts = k.split("|", 2)
                if len(parts) == 3:
                    out[(int(parts[0]), parts[1], parts[2])] = float(ts)
            return out
        except Exception:
            return {}

    def _save_dedup(self) -> None:
        try:
            os.makedirs(os.path.dirname(_DEDUP_FILE), exist_ok=True)
            now = time.time()
            raw = {f"{t}|{kind}|{val}": ts
                   for (t, kind, val), ts in self._recent_msgs.items()
                   if now - ts < DUP_WINDOW_SEC}
            with open(_DEDUP_FILE, "w", encoding="utf-8") as f:
                json.dump(raw, f)
        except Exception as e:
            log.warning("не удалось сохранить дедуп: %s", e)

    def _load_sent_msgs(self) -> dict[str, float]:
        try:
            with open(_SENT_MSGS_FILE, encoding="utf-8") as f:
                raw = json.load(f)
            now = time.time()
            return {k: float(ts) for k, ts in raw.items()
                    if now - float(ts) < _SENT_MSGS_WINDOW_SEC}
        except Exception:
            return {}

    def _save_sent_msgs(self) -> None:
        try:
            os.makedirs(os.path.dirname(_SENT_MSGS_FILE), exist_ok=True)
            now = time.time()
            raw = {k: ts for k, ts in self._sent_msgs.items()
                   if now - ts < _SENT_MSGS_WINDOW_SEC}
            with open(_SENT_MSGS_FILE, "w", encoding="utf-8") as f:
                json.dump(raw, f)
        except Exception as e:
            log.warning("не удалось сохранить реестр разосланных сообщений: %s", e)

    def _load_notify_state(self) -> dict[str, float]:
        try:
            with open(_NOTIFY_STATE_FILE, encoding="utf-8") as f:
                raw = json.load(f)
            return {str(k): float(v) for k, v in raw.items()}
        except Exception:
            return {}

    def _save_notify_state(self) -> None:
        try:
            os.makedirs(_STATE_DIR, exist_ok=True)
            with open(_NOTIFY_STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(self._notify_state, f)
        except Exception as e:
            log.warning("не удалось сохранить notify_state: %s", e)

    def _should_notify(self, key: str) -> bool:
        """True — можно слать предупреждение ПРЯМО СЕЙЧАС (не слали про этот key
        последние _NOTIFY_COOLDOWN_SEC, включая рестарты процесса). Сама отмечает
        факт отправки — вызывающая сторона не должна дублировать запись."""
        last = self._notify_state.get(key)
        if last is not None and time.time() - last < _NOTIFY_COOLDOWN_SEC:
            return False
        self._notify_state[key] = time.time()
        self._save_notify_state()
        return True

    def _clear_notify(self, key: str) -> None:
        """Аккаунт починился — снять отметку, чтобы СЛЕДУЮЩИЙ отдельный обрыв
        уведомил заново (не ждал остатка суточного кулдауна от старой поломки)."""
        if key in self._notify_state:
            del self._notify_state[key]
            self._save_notify_state()

    # Ключи уведомлений по WhatsApp-аккаунту РАЗВЕДЕНЫ на две ступени (разбор 07.08).
    # Раньше все три места (мёртв при старте / застрял / умер на ходу) писали в один
    # ключ f"wa:{id}" с суточным кулдауном. Из-за этого ПЕРВОЕ же — и, как выяснилось,
    # ЛОЖНОЕ — жёлтое «не может переподключиться» занимало ключ на 24 часа и глушило
    # настоящее красное «нужна новая привязка». У клиента (аккаунт 10) это выглядело
    # так: жёлтое пришло 06.08 19:57, а обе последующие попытки сказать правду —
    # 06.08 21:38 и 07.08 11:36 — система подавила сама. Клиент до сих пор не знает,
    # что номер отвязан. Теперь ступени независимы: эскалация «жёлтое → красное»
    # обязана пробивать кулдаун, а не блокироваться им.
    @staticmethod
    def _wa_stuck_key(account_id: int) -> str:
        return f"wa:stuck:{account_id}"

    @staticmethod
    def _wa_dead_key(account_id: int) -> str:
        return f"wa:dead:{account_id}"

    def _clear_wa_notify(self, account_id: int) -> None:
        """Снять ОБЕ ступени сразу — аккаунт снова в сети."""
        self._clear_notify(self._wa_stuck_key(account_id))
        self._clear_notify(self._wa_dead_key(account_id))
        # legacy-ключ прежней схемы: без этого аккаунт, «залипший» на старом
        # f"wa:{id}" до обновления, молчал бы остаток суток уже без причины.
        self._clear_notify(f"wa:{account_id}")

    def _sent_key(self, tenant_id: int, chat_id, message_id) -> str:
        return f"{tenant_id}|{chat_id}|{message_id}"

    def _mark_sent(self, tenant_id: int, chat_id, message_id) -> None:
        """Запомнить, что заявка из этого сообщения уже пошла в рассылку — правка
        того же сообщения через час не должна разослать её второй раз."""
        self._sent_msgs[self._sent_key(tenant_id, chat_id, message_id)] = time.time()
        self._save_sent_msgs()

    def _already_sent(self, tenant_id: int, chat_id, message_id) -> bool:
        ts = self._sent_msgs.get(self._sent_key(tenant_id, chat_id, message_id))
        return ts is not None and (time.time() - ts) < _SENT_MSGS_WINDOW_SEC

    def _forget_dedup(self, tenant_id: int, message_id, text: str = "",
                      source_chat_id=None) -> None:
        """Забыть дедуп ЭТОЙ заявки — чтобы клиент мог перезакинуть её, если рассылка
        оборвалась и часть партнёров ничего не получила. Снимаем: id-метку,
        метку двойной доставки (txt) и чат-покрытие (иначе заявка не вернулась бы в
        те чаты, куда «как бы уже ушла»)."""
        self._recent_msgs.pop((tenant_id, "id", str(message_id)), None)
        norm = re.sub(r"\s+", " ", (text or "").strip().lower())
        if norm:
            txt_key = (tenant_id, "txt",
                       hashlib.md5(f"{source_chat_id}|{norm}".encode("utf-8")).hexdigest())
            self._recent_msgs.pop(txt_key, None)
        key = self._text_key(tenant_id, text)
        if key:
            self._req_chats.pop(key, None)
        self._save_dedup()

    def _text_key(self, tenant_id: int, text: str):
        norm = re.sub(r"\s+", " ", (text or "").strip().lower())
        if not norm:
            return None
        return (tenant_id, hashlib.md5(norm.encode("utf-8")).hexdigest())

    def _covered_chats(self, tenant_id: int, text: str) -> set:
        """Чаты, куда эта заявка уже ушла (в пределах окна) — их исключаем из выбора,
        чтобы одна заявка не попадала в чат дважды (в т.ч. от другого менеджера)."""
        key = self._text_key(tenant_id, text)
        if not key:
            return set()
        now = time.time()
        chats = self._req_chats.get(key)
        if not chats:
            return set()
        fresh = {c: ts for c, ts in chats.items() if now - ts < REQ_CHATS_WINDOW}
        if fresh:
            self._req_chats[key] = fresh
        else:
            self._req_chats.pop(key, None)
        return set(fresh.keys())

    def _unmark_chats_covered(self, tenant_id: int, text: str, chat_ids) -> None:
        """Снять пометку «заявка сюда ушла» — когда рассылки на самом деле НЕ было.

        Разбор 11.08. Чаты помечаются покрытыми ОПТИМИСТИЧНО, ещё на этапе
        предпросмотра: так параллельная заявка другого менеджера не задублирует
        чат. Но при «❌ Отмена» пометка оставалась висеть 6 часов
        (REQ_CHATS_WINDOW), и человек, отправивший ту же заявку заново, получал
        резко меньший охват — вплоть до нуля — без единого объяснения. Отмена
        обязана возвращать всё как было.
        """
        key = self._text_key(tenant_id, text)
        if not key or not chat_ids:
            return
        d = self._req_chats.get(key)
        if not d:
            return
        for c in chat_ids:
            d.pop(str(c), None)
        if not d:
            self._req_chats.pop(key, None)

    def _mark_chats_covered(self, tenant_id: int, text: str, chat_ids) -> None:
        """Запомнить, что заявка ушла в эти чаты (оптимистично, сразу после выбора —
        чтобы параллельная заявка другого менеджера не задублировала чат)."""
        key = self._text_key(tenant_id, text)
        if not key or not chat_ids:
            return
        now = time.time()
        d = self._req_chats.setdefault(key, {})
        for c in chat_ids:
            d[str(c)] = now
        # не даём словарю расти бесконечно
        if len(self._req_chats) > 2000:
            cutoff = now - REQ_CHATS_WINDOW
            self._req_chats = {
                k: {c: ts for c, ts in v.items() if ts >= cutoff}
                for k, v in self._req_chats.items()}
            self._req_chats = {k: v for k, v in self._req_chats.items() if v}

    def _is_duplicate(self, tenant_id: int, message_id, text: str = "",
                      window_sec: float = DUP_WINDOW_SEC, source_chat_id=None) -> bool:
        """Двойная доставка ОДНОГО сообщения: тот же id ИЛИ то же событие (тот же
        чат-источник + тот же текст) за секунды. ВАЖНО: ключ текста включает
        chat_id источника — иначе заявка от ДРУГОГО менеджера (другой чат-источник)
        с тем же текстом ошибочно считалась бы дублем и не рассылалась совсем."""
        now = time.time()
        if len(self._recent_msgs) > 5000:
            self._recent_msgs = {k: v for k, v in self._recent_msgs.items() if now - v < window_sec}
        id_key = (tenant_id, "id", str(message_id))
        norm = re.sub(r"\s+", " ", (text or "").strip().lower())
        # source_chat вшиваем В ХЭШ (ключ остаётся 3-элементным — так его умеют
        # сериализовать _save_dedup/_load_dedup): заявка с тем же текстом, но из
        # ДРУГОГО чата-источника (другой менеджер) не считается двойной доставкой.
        txt_key = ((tenant_id, "txt",
                    hashlib.md5(f"{source_chat_id}|{norm}".encode("utf-8")).hexdigest())
                   if norm else None)

        dup = False
        notify = False
        last = self._recent_msgs.get(id_key)
        if last is not None and (now - last) < window_sec:
            dup = True
        if txt_key is not None:
            lastt = self._recent_msgs.get(txt_key)
            if lastt is not None and (now - lastt) < window_sec:
                dup = True
            self._recent_msgs[txt_key] = now
        self._recent_msgs[id_key] = now
        self._save_dedup()   # на диск сразу: рестарт не должен «забыть» разосланную заявку
        return dup, notify

    # --------------------------- загрузка данных -----------------------------
    async def _load_cat_refs(self, tenant_id: int) -> list[routing.CatRef]:
        async with get_session() as s:
            cats = await repo.list_categories(s, tenant_id)
            return [routing.CatRef(c.id, c.name, list(c.keywords or [])) for c in cats]

    async def _load_group_refs(self, tenant_id: int, platform: Platform) -> list[routing.GroupRef]:
        async with get_session() as s:
            groups = await repo.list_groups(s, tenant_id, platform)
            # мёртвые получатели (5 неудач подряд) исключаем — не долбимся в них вечно
            groups = [g for g in groups if not getattr(g, "disabled", False)]
            # СТРАХОВКА: чат-источник и чат-отчётов не должны быть получателями, даже
            # если попали в список раньше (ручным добавлением или старым импортом) —
            # иначе заявка возвращается в рабочую группу менеджеров и во «входящие»
            # движка, создавая шум и риск эха.
            skip = {str(x.chat_id) for x in await repo.list_sources(s, tenant_id)}
            rc = await repo.get_report_chat(s, tenant_id)
            if rc:
                skip.add(str(rc.chat_id))
            if skip:
                groups = [g for g in groups
                          if str(g.group_id) not in skip
                          and str(g.group_id).lstrip("-") not in {x.lstrip("-") for x in skip}]
            return [
                routing.GroupRef(
                    id=g.id, platform=g.platform.value, group_id=g.group_id,
                    title=g.title, category_id=g.category_id,
                    extra_cats=tuple(sorted(repo.group_cat_ids(g)
                                            - ({g.category_id} if g.category_id else set()))),
                    account_id=g.account_id, is_free_tech=g.is_free_tech,
                    is_universal=g.is_universal, is_blacklist=g.is_blacklist,
                    is_crew=g.is_crew,
                )
                for g in groups
            ]

    async def _source_ids(self, tenant_id: int, platform: Platform) -> list[int]:
        async with get_session() as s:
            sources = await repo.list_sources(s, tenant_id)
        return [int(x.chat_id) for x in sources
                if x.platform == platform and str(x.chat_id).lstrip("-").isdigit()]

    async def _wa_source_ids(self, tenant_id: int) -> list[str]:
        """Чаты-источники WhatsApp — это jid'ы (строки), не int, поэтому отдельный
        геттер (обычный _source_ids отфильтровал бы их как «не число»)."""
        async with get_session() as s:
            sources = await repo.list_sources(s, tenant_id)
        return [str(x.chat_id) for x in sources if x.platform == Platform.whatsapp]

    async def _wa_incoming_loop(self):
        """Быстрый (раз в 3с) опрос заявок из WhatsApp-источника. Воркер кладёт в
        очередь только сообщения групп-источников, поэтому здесь просто прогоняем их
        через общий разбор #заявка (handle_request сам делает дедуп и рассылку)."""
        while True:
            try:
                await asyncio.sleep(3)
                for aid, w in list(self._wa_workers.items()):
                    tenant_id = self._acc_tenant.get(aid)
                    if not tenant_id or not hasattr(w, "pop_incoming"):
                        continue
                    try:
                        msgs = await w.pop_incoming()
                    except Exception:
                        continue
                    for m in (msgs or []):
                        try:
                            await self.handle_request(
                                tenant_id, m.get("chat_id", ""), m.get("msg_id", ""),
                                m.get("text", ""), source_account_id=aid)
                        except Exception:
                            log.exception("tenant %s: ошибка обработки WA-заявки", tenant_id)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("wa incoming loop: %s", e)

    def _make_callback(self, tenant_id: int):
        async def _cb(chat_id: int, message_id: int, text: str, is_edit: bool = False,
                      source_account_id: int | None = None, sender_uid: str | None = None):
            await self.handle_request(tenant_id, chat_id, message_id, text,
                                      is_edit=is_edit, source_account_id=source_account_id,
                                      sender_uid=sender_uid)
        return _cb

    # --------------------------- жизненный цикл ------------------------------
    def ensure_background(self) -> None:
        """Поднять фоновые циклы (пульс + учёт активности) независимо от тенантов.

        Раньше они стартовали только внутри start_tenant. Если ни один тенант не
        поднялся (нет аккаунтов, нет сети при старте), пульс не писался вообще —
        и сторож убивал совершенно здоровый процесс каждые 60 секунд.
        """
        if self._activity_task is None or self._activity_task.done():
            self._activity_task = asyncio.create_task(self._activity_loop(), name="activity_loop")
        if self._heartbeat_task is None or self._heartbeat_task.done():
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name="heartbeat")
        if self._wa_incoming_task is None or self._wa_incoming_task.done():
            self._wa_incoming_task = asyncio.create_task(
                self._wa_incoming_loop(), name="wa_incoming")

    async def start_tenant(self, tenant_id: int) -> int:
        """Поднять активные аккаунты тенанта (Telegram + MAX). Возвращает число воркеров."""
        self.ensure_background()
        # Каждый канал поднимаем независимо: авария одного (битая сессия, недоступный
        # воркер) раньше отменяла запуск остальных — контора оставалась вообще без
        # рассылки из-за одного плохого аккаунта.
        started = 0
        for name, starter in (("Telegram", self._start_tenant_tg),
                              ("MAX", self._start_tenant_max),
                              ("WhatsApp", self._start_tenant_wa)):
            try:
                started += await starter(tenant_id)
            except Exception as e:
                log.error("tenant %s: канал %s не поднялся: %s", tenant_id, name, e)
        return started

    async def _start_tenant_tg(self, tenant_id: int) -> int:
        started = 0
        async with get_session() as s:
            accounts = await repo.list_accounts(s, tenant_id, Platform.telegram)
        source_ids = await self._source_ids(tenant_id, Platform.telegram)
        for acc in accounts:
            if acc.status != AccountStatus.active or acc.id in self._tg_workers:
                if acc.id in self._tg_workers:
                    started += 1
                continue
            # Расшифровка внутри try: битый секрет (напр. сменился SAAS_SECRET_KEY)
            # раньше выбрасывал исключение мимо обработчика и валил запуск канала.
            try:
                async with get_session() as s:
                    session = await repo.get_account_session(s, acc.id)
            except Exception as e:
                log.error("tenant %s: аккаунт %s — не расшифровать сессию (%s). "
                          "Переподключите номер в кабинете.", tenant_id, acc.id, e)
                continue
            if not session:
                continue
            try:
                # device_fp — из БД, а НЕ пересчитанный из id: см. TelegramWorker.
                worker = TelegramWorker(session, proxy=acc.proxy, account_id=acc.id,
                                        device_fp=getattr(acc, "device_fp", "") or "")
                worker.account_id = acc.id  # для маршрутизации заявок по менеджеру
                await worker.start(source_ids if acc.is_source else [],
                                   self._make_callback(tenant_id),
                                   on_activity=self._activity_hook(tenant_id, Platform.telegram),
                                   on_reply=self._reply_hook(tenant_id))
                self._tg_workers[acc.id] = worker
                self._acc_tenant[acc.id] = tenant_id
                started += 1
                await self._remember_self_uid(worker, acc.id)
                log.info("tenant %s: TG-воркер аккаунта %s запущен", tenant_id, acc.id)
                self._spawn(self.auto_import_on_connect(tenant_id, Platform.telegram, acc.id))
            except Exception as e:
                log.warning("tenant %s: TG аккаунт %s не поднялся: %s", tenant_id, acc.id, e)
        return started

    async def _start_tenant_max(self, tenant_id: int) -> int:
        started = 0
        async with get_session() as s:
            accounts = await repo.list_accounts(s, tenant_id, Platform.max)
        source_ids = set(await self._source_ids(tenant_id, Platform.max))
        for acc in accounts:
            if acc.status != AccountStatus.active:
                continue
            existing = self._max_workers.get(acc.id)
            if existing is not None:
                # ЗОМБИ-ЗАПИСЬ (разбор 17.08): раньше присутствие ключа в
                # словаре само по себе значило «жив» навсегда, даже когда
                # клиент внутри давно умер и не восстал сам. Теперь смотрим на
                # реальное состояние: .started — реально на связи; задача ещё
                # не завершилась — MaxAccount._run() сам сейчас пытается
                # переподключиться (транзитный обрыв, обычное дело у MAX раз в
                # ~5 минут) — в обоих случаях НЕ мешаем. Только если задача
                # УЖЕ завершилась, а started всё ещё False — это настоящий
                # зомби (постоянный отказ вроде FAIL_LOGIN_TOKEN), пересоздаём.
                task_alive = existing._task is not None and not existing._task.done()
                if existing.started or task_alive:
                    started += 1
                    continue
                self._max_workers.pop(acc.id, None)
                try:
                    await existing.stop()
                except Exception:
                    pass
            # сессия MAX хранится pymax'ом в work_dir на диске
            import os
            wd = max_adapter.account_work_dir(acc.id)
            # ПРОВЕРЯЕМ СОДЕРЖИМОЕ, а не наличие файла (разбор 18.08).
            # Раньше здесь стояло os.path.exists(session.db). Когда MAX
            # инвалидировал токены, pymax вычистил записи, но файл на диске
            # остался (12 КБ, таблица sessions — 0 строк). Проверка проходила,
            # аккаунт поднимался, pymax не находил сессию и ЗАКАЗЫВАЛ У MAX
            # НОВУЮ SMS — каждые 5 минут по трём номерам. Клиент получил 286
            # кодов и спросил «это бот хуярит?».
            if not max_adapter.has_saved_session(wd):
                # 09.08: раньше тут был просто `continue` — аккаунт со статусом
                # active в базе, но без сессии на диске, пропадал НАВСЕГДА и молча.
                # Ровно так вышло с MAX +79055535869 (acc 1): в базе active, папки
                # max_cache/1 нет, в логе — ни строчки, владелец уверен, что канал
                # работает. Теперь это видно в логе и один раз сообщается владельцу.
                log.warning("tenant %s: MAX-аккаунт %s (%s) числится active, но рабочей "
                            "сессии нет (%s) — нужен повторный вход из кабинета; "
                            "SMS сам НЕ запрашиваю",
                            tenant_id, acc.id, acc.phone, wd)
                self._max_note_fail(tenant_id, acc.id, acc.phone,
                                    "сессия недействительна — нужен вход из кабинета")
                continue
            try:
                ma = max_adapter.MaxAccount(
                    acc.id, acc.phone, wd,
                    on_request=self._make_callback(tenant_id),
                    source_ids=source_ids if acc.is_source else set(),
                    on_activity=self._activity_hook(tenant_id, Platform.max),
                )
                if await ma.start_existing():
                    self._max_workers[acc.id] = ma
                    self._acc_tenant[acc.id] = tenant_id
                    started += 1
                    self._max_fail_count.pop(acc.id, None)
                    self._clear_notify(f"max:{acc.id}")
                    await self._remember_self_uid(ma, acc.id)
                    log.info("tenant %s: MAX-воркер аккаунта %s запущен", tenant_id, acc.id)
                    self._spawn(self.auto_import_on_connect(tenant_id, Platform.max, acc.id))
                else:
                    err = ma._error
                    await ma.stop()
                    self._max_note_fail(tenant_id, acc.id, acc.phone, err)
            except Exception as e:
                log.warning("tenant %s: MAX аккаунт %s не поднялся: %s", tenant_id, acc.id, e)
                self._max_note_fail(tenant_id, acc.id, acc.phone, str(e))
        return started

    def _max_note_fail(self, tenant_id: int, account_id: int, phone: str, err: str) -> None:
        """Устойчивый (не транзитный) отказ MAX-аккаунта на self-heal-проходе —
        предупредить владельца ОДИН раз. Без этого канал молча не работал сутками
        (см. FAIL_LOGIN_TOKEN на аккаунте 4, замеченный только руками 04.08 —
        владелец о нём не знал, потому что раньше уведомлял только WhatsApp)."""
        n = self._max_fail_count.get(account_id, 0) + 1
        self._max_fail_count[account_id] = n
        if n < 2 or not self._should_notify(f"max:{account_id}"):
            return  # первый провал — может быть транзитный обрыв сети, не спамим сразу
        log.warning("tenant %s: MAX-аккаунт %s (%s) не поднимается %s раз(а) подряд — "
                    "предупреждаю владельца (%s)", tenant_id, account_id, phone, n, err)
        self._spawn(self._send_plain_report(
            tenant_id,
            f"🔴 MAX {phone or ('#' + str(account_id))} отключился (сессия повреждена, "
            "нужна новая привязка) — рассылка по нему НЕ идёт.\n"
            "Переподключите: «📱 Подключить аккаунт» → MAX → тот же номер."))

    async def _start_tenant_wa(self, tenant_id: int) -> int:
        """Восстановить WhatsApp-аккаунты (сессия в wa_auth). WA — только рассылка."""
        from app import config as _cfg
        if not _cfg.WHATSAPP_ENABLED:
            return 0  # WhatsApp выключен глобально — воркер не поднимаем, пуш-спама нет
        started = 0
        async with get_session() as s:
            accounts = await repo.list_accounts(s, tenant_id, Platform.whatsapp)
        # Один и тот же номер WhatsApp нельзя держать активным в ДВУХ кабинетах:
        # две Baileys-сессии одного номера выбивают друг друга («connection replaced»,
        # code 428) и на каждом переподключении шлют клиенту пуш «синхронизация
        # завершена» — бесконечный спам. Запоминаем уже поднятые номера.
        busy_phones = set()
        for aid_busy, tid_busy in self._acc_tenant.items():
            if aid_busy in self._wa_workers:
                ph = self._wa_phone.get(aid_busy)
                if ph:
                    busy_phones.add(ph)
        for acc in accounts:
            if acc.id in self._wa_workers:
                started += 1
                continue
            # error/blocked — сознательно выключенные номера не трогаем. А вот
            # awaiting_code ВОССТАНАВЛИВАЕМ: привязка могла завершиться ПОЗЖЕ окна
            # ожидания кабинета (клиент возился с экраном Wi-Fi WhatsApp), сессия на
            # диске есть — номер по факту подключён, просто БД об этом не узнала.
            if acc.status not in (AccountStatus.active, AccountStatus.awaiting_code):
                continue
            if acc.id in self._wa_dormant:
                continue  # мёртвый номер — не будим, пока клиент не переподключит сам
            if acc.phone and acc.phone in busy_phones:
                log.warning("tenant %s: WhatsApp %s уже активен в другом кабинете — "
                            "второй сеанс НЕ поднимаю (иначе пуши «синхронизация» без конца)",
                            tenant_id, acc.phone)
                continue
            try:
                # ВОССТАНОВЛЕНИЕ по сохранённой сессии, pair=False: код НЕ запрашиваем.
                # Незалогинившийся аккаунт останется в покое и не будет слать клиенту
                # бесконечные пуши «введите код». Регистрируем воркер ТОЛЬКО если
                # аккаунт реально поднялся (иначе движок считал бы мёртвый номер живым).
                res = await wa_adapter.begin_login(acc.id, acc.phone, pair=False)
                if res and not res.get("error") and (res.get("connected") or res.get("registered")):
                    w = wa_adapter.WaAccount(acc.id)
                    self._wa_workers[acc.id] = w
                    self._wa_phone[acc.id] = acc.phone
                    self._acc_tenant[acc.id] = tenant_id
                    self._clear_wa_notify(acc.id)   # обе ступени: и «застрял», и «умер»
                    self._wa_disconnected_since.pop(acc.id, None)
                    if acc.phone:
                        busy_phones.add(acc.phone)  # чтобы дубль в этом же тенанте тоже пропустить
                    started += 1
                    # Привязка завершилась ПОЗЖЕ окна ожидания кабинета — БД осталась
                    # в awaiting_code, а номер подключён. Синхронизируем статус, иначе
                    # клиент видит «ждёт код», а рассылка по нему не идёт.
                    if acc.status != AccountStatus.active:
                        async with get_session() as s2:
                            await repo.set_account_status(s2, acc.id, AccountStatus.active)
                        log.info("tenant %s: WA-аккаунт %s был awaiting_code, а по факту "
                                 "подключён — статус синхронизирован на active", tenant_id, acc.id)
                    log.info("tenant %s: WA-аккаунт %s восстановлен", tenant_id, acc.id)
                    # если аккаунт — источник, сообщаем воркеру, какие чаты слушать
                    if acc.is_source:
                        w.set_sources(await self._wa_source_ids(tenant_id))
                    self._spawn(self.auto_import_on_connect(tenant_id, Platform.whatsapp, acc.id))
                elif res and not res.get("error"):
                    # Не поднялся → в «спящие»: самолечение его больше не трогает,
                    # чтобы мёртвый номер не слал пуши «синхронизация» бесконечно.
                    self._wa_dormant.add(acc.id)
                    log.info("tenant %s: WA-аккаунт %s не залогинен — в покое "
                             "(переподключить можно из кабинета)", tenant_id, acc.id)
                    # Аккаунт УЖЕ был мёртв ДО подъёма движка (не отвалился при нас, а
                    # значит _wa_health_check его не увидит — он никогда не попадёт в
                    # self._wa_workers). Без этого владелец узнавал бы о мёртвом номере
                    # только по «Доставлено: 0 из N» на каждой заявке молча, как раньше.
                    if self._should_notify(self._wa_dead_key(acc.id)):
                        st = await wa_adapter.WORKER.get("/status", {"account_id": str(acc.id)})
                        terminal = bool(st and st.get("terminal"))
                        if terminal:
                            text = (f"🔴 WhatsApp {acc.phone or ('#' + str(acc.id))} "
                                    "отвязан самим WhatsApp — рассылка по нему НЕ идёт.\n"
                                    "Нужна повторная привязка: «📱 Подключить аккаунт» → "
                                    "WhatsApp → тот же номер.")
                        else:
                            text = (f"🔴 WhatsApp {acc.phone or ('#' + str(acc.id))} не в "
                                    "сети — рассылка по нему НЕ идёт.\n"
                                    "Сессия цела, отвязки не было: проверьте, что телефон "
                                    "с этим номером в сети и WhatsApp на нём открыт. "
                                    "Привязывать заново стоит только если это не помогло — "
                                    "лишняя привязка присылает уведомление «связано новое "
                                    "устройство» и сбрасывает налаженную сессию.")
                        self._spawn(self._send_plain_report(tenant_id, text))
            except Exception as e:
                log.warning("tenant %s: WA аккаунт %s не поднялся: %s", tenant_id, acc.id, e)
        return started

    # -------------------------- WhatsApp: логин из бота ----------------------
    async def wa_begin_login(self, tenant_id: int, account_id: int, phone: str,
                             mode: str = "code") -> dict:
        from app import config as _cfg
        if not _cfg.WHATSAPP_ENABLED:
            # WhatsApp выключен — не даём даже начать привязку (иначе линк-устройство
            # снова начнёт флапать и слать пуши «синхронизация»).
            return {"error": "WhatsApp временно отключён. Используйте Telegram или MAX."}
        # ЯВНАЯ привязка из кабинета — pair=True, код запрашивать можно.
        # mode="qr" — вместо 8-значного кода показываем QR (обход 405).
        self._acc_tenant[account_id] = tenant_id
        self._wa_dormant.discard(account_id)  # клиент сам переподключает — будим
        return await wa_adapter.begin_login(account_id, phone, pair=True, mode=mode)

    async def wa_qr(self, account_id: int) -> str:
        """Свежий QR для перерисовки картинки в кабинете (WhatsApp обновляет ~20с)."""
        return await wa_adapter.get_qr(account_id)

    async def wa_is_connected(self, account_id: int) -> bool:
        """Подключился ли аккаунт (чтобы прекратить перерисовывать QR)."""
        try:
            st = await wa_adapter.WORKER.get("/status", {"account_id": str(account_id)})
            return bool(st and st.get("connected"))
        except Exception:
            return False

    async def wa_finalize(self, tenant_id: int, account_id: int, timeout: float = 120) -> bool:
        """Дождаться подключения (клиент ввёл код) и зарегистрировать воркер."""
        connected = await wa_adapter.poll_connected(account_id, timeout=timeout)
        if connected:
            self._wa_dormant.discard(account_id)
            self._clear_wa_notify(account_id)   # обе ступени: и «застрял», и «умер»
            self._wa_disconnected_since.pop(account_id, None)
            self._wa_workers[account_id] = wa_adapter.WaAccount(account_id)
            self._acc_tenant[account_id] = tenant_id
            try:
                async with get_session() as s:
                    a = await s.get(Account, account_id)
                    if a:
                        self._wa_phone[account_id] = a.phone
            except Exception:
                pass
            # свежий логин → сразу авто-подбор групп (с доборами по мере догрузки имён)
            self._spawn(self.auto_import_on_connect(tenant_id, Platform.whatsapp, account_id, fresh=True))
        return connected

    async def _wa_health_check(self):
        """Проверить УЖЕ поднятые WhatsApp-аккаунты (self._wa_workers).

        _start_tenant_wa (самолечение при старте) пропускает всё, что есть в
        self._wa_workers, СЧИТАЯ это живым. Но воркер (worker.js) внутри себя может
        уйти в dormant ПОСЛЕ старта — лимит реконнектов при незавершённой привязке,
        зацикленный 515 — а Python об этом не узнаёт: рассылка на каждой заявке
        молча уходит в /send, получает {"error": "whatsapp offline"}, и владелец
        видит «📬 Доставлено: 0 из N» на каждой заявке без единого объяснения, что
        чинить. Снимаем мёртвый аккаунт с рассылки и предупреждаем владельца ОДИН
        раз. Для НЕ-dormant, но долго не подключающихся аккаунтов — см.
        _WA_STUCK_SEC (модульная константа выше): предупреждаем, но НЕ снимаем с
        рассылки (worker.js
        продолжает пробовать сам)."""
        if not self._wa_workers:
            return
        # ВЕСЬ Node-процесс воркера может быть мёртв целиком (крах, ручной kill при
        # деплое) — это НЕ то же самое, что dormant одного аккаунта: свежий процесс
        # не помнит НИ ОДНОГО аккаунта, а self._wa_workers лгут все разом (каждый
        # /status на самом деле придёт от НОВОГО процесса как «неизвестный аккаунт»).
        # Без этой проверки движок долбился бы в /incoming и /send в пустоту до
        # следующего перезапуска ВСЕГО процесса, а обычный проход ниже принял бы
        # «не отвечает» за одиночный сбой и ничего не предпринял.
        if not await wa_adapter.WORKER._alive():
            dead_tenants = {self._acc_tenant[aid] for aid in self._wa_workers
                            if aid in self._acc_tenant}
            log.warning("WA worker-процесс мёртв (%d аккаунтов считались живыми) — "
                        "поднимаю заново и переподключаю", len(self._wa_workers))
            self._wa_workers.clear()
            if await wa_adapter.WORKER.ensure():
                for tid in dead_tenants:
                    try:
                        await self._start_tenant_wa(tid)
                    except Exception as e:
                        log.warning("восстановление WA тенанта %s после падения "
                                    "воркера: %s", tid, e)
            else:
                log.warning("WA worker-процесс не поднялся: %s", wa_adapter.WORKER.last_error)
            return  # аккаунты уже пересобраны выше — обычный проход в этот тик не нужен
        for acc_id in list(self._wa_workers.keys()):
            try:
                st = await wa_adapter.WORKER.get("/status", {"account_id": str(acc_id)})
            except Exception:
                continue
            if not st:
                continue  # воркер не ответил — не хороним по одному пропущенному опросу
            if st.get("connected"):
                self._wa_disconnected_since.pop(acc_id, None)  # снова жив — сброс таймера
                # Разбор 07.08. Две проблемы решаются здесь.
                # (1) Клиенту сообщали ТОЛЬКО о поломках и ни разу — о починке, отсюда
                #     ощущение «бот всё время пишет что-то плохое». Если мы его уже
                #     потревожили — обязаны закрыть тему.
                # (2) _clear_notify на этой ветке НЕ вызывался вообще: аккаунт, который
                #     отвалился, получил предупреждение и сам восстановился, навсегда
                #     оставлял отметку — и СЛЕДУЮЩИЙ, уже настоящий сбой в пределах
                #     суток проходил молча (кулдаун 24ч). Тихая потеря рассылки.
                if self._notify_state.get(self._wa_stuck_key(acc_id)) is not None \
                        or self._notify_state.get(self._wa_dead_key(acc_id)) is not None \
                        or self._notify_state.get(f"wa:{acc_id}") is not None:
                    tenant_id = self._acc_tenant.get(acc_id)
                    phone = self._wa_phone.get(acc_id, "")
                    if tenant_id is not None:
                        self._spawn(self._send_plain_report(
                            tenant_id,
                            f"🟢 WhatsApp {phone or ('#' + str(acc_id))} снова в сети — "
                            "рассылка по нему возобновлена, делать ничего не нужно."))
                    self._clear_wa_notify(acc_id)
                continue
            if not st.get("dormant"):
                # ещё сам пытается переподключиться (транзитный обрыв, включая бывшие
                # «терминальные» коды — см. _WA_STUCK_SEC выше) — с рассылки НЕ снимаем.
                # Но если это тянется СЛИШКОМ долго — предупреждаем ОДИН раз, не мешая
                # worker.js продолжать пробовать самому.
                tenant_id = self._acc_tenant.get(acc_id)
                first_seen = self._wa_disconnected_since.setdefault(acc_id, time.time())
                stuck_for = time.time() - first_seen
                if stuck_for < _WA_STUCK_SEC:
                    continue
                if tenant_id is None or not self._should_notify(self._wa_stuck_key(acc_id)):
                    continue
                phone = self._wa_phone.get(acc_id, "")
                log.warning("tenant %s: WA-аккаунт %s (%s) не подключается уже %.0f мин "
                            "(всё ещё пробует сам) — предупреждаю владельца", tenant_id,
                            acc_id, phone, stuck_for / 60)
                self._spawn(self._send_plain_report(
                    tenant_id,
                    f"🟡 WhatsApp {phone or ('#' + str(acc_id))} не в сети уже "
                    f"{int(stuck_for // 60)} мин — рассылка по нему сейчас не идёт.\n"
                    "Для WhatsApp это обычная история: связанное устройство теряет "
                    "связь и поднимается само. Бот продолжает попытки и напишет, "
                    "когда связь вернётся, — от вас ничего не требуется.\n"
                    "⚠️ Не привязывайте номер заново «на всякий случай»: каждая "
                    "лишняя привязка присылает вам уведомление «связано новое "
                    "устройство» и сбрасывает уже налаженную сессию. Если номер "
                    "подключён меньше суток, переподключения нормальны — дайте день."))
                continue
            # dormant=true: worker.js сдался, сам больше НЕ переподключится.
            tenant_id = self._acc_tenant.get(acc_id)
            self._wa_workers.pop(acc_id, None)
            self._wa_dormant.add(acc_id)
            self._wa_disconnected_since.pop(acc_id, None)
            phone = self._wa_phone.get(acc_id, "")
            terminal = bool(st.get("terminal"))
            log.warning("tenant %s: WA-аккаунт %s (%s) умер (terminal=%s) — снят с "
                        "рассылки", tenant_id, acc_id, phone, terminal)
            # Красное шлём по СВОЕМУ ключу: ложное/раннее жёлтое больше не может его
            # заглушить на сутки (разбор 07.08 — именно так клиент и не узнал правду).
            if tenant_id is None or not self._should_notify(self._wa_dead_key(acc_id)):
                continue
            # Терминальный случай (401 — WhatsApp реально снял устройство) и
            # нетерминальный различаются для владельца принципиально: в первом
            # привязка заново ОБЯЗАТЕЛЬНА, во втором — это последнее средство, и
            # звать на неё нельзя, иначе человек плодит себе пуши «связано новое
            # устройство» там, где хватило бы подождать (разбор 09.08).
            if terminal:
                text = (f"🔴 WhatsApp {phone or ('#' + str(acc_id))} отвязан самим "
                        "WhatsApp — рассылка по нему больше НЕ идёт.\n"
                        "Тут нужна повторная привязка, сам он не вернётся: "
                        "«📱 Подключить аккаунт» → WhatsApp → тот же номер.")
            else:
                text = (f"🔴 WhatsApp {phone or ('#' + str(acc_id))} не смог "
                        "восстановить связь — рассылка по нему сейчас НЕ идёт.\n"
                        "Сессия цела, отвязки не было. Обычно достаточно проверить, "
                        "что телефон с этим номером в сети и WhatsApp на нём открыт — "
                        "связь поднимется сама.\n"
                        "Привязывать заново стоит только если это не помогло за "
                        "несколько часов: лишняя привязка присылает уведомление "
                        "«связано новое устройство» и сбрасывает налаженную сессию.")
            self._spawn(self._send_plain_report(tenant_id, text))

    # -------------------------- MAX: логин из бота ---------------------------
    async def max_begin_login(self, tenant_id: int, account_id: int, phone: str,
                              is_source: bool) -> tuple[str, str]:
        # Повторный логин того же номера: старый объект надо ОСТАНОВИТЬ, иначе он
        # остаётся жить зомби (держит соединение и продолжает обрабатывать события).
        old = self._max_logins.pop(account_id, None) or self._max_workers.pop(account_id, None)
        if old is not None:
            try:
                await old.stop()
            except Exception:
                pass
        # СВЕЖИЙ ИНТЕРАКТИВНЫЙ ЛОГИН → сносим прежнюю сессию pymax в рабочей папке.
        # Если оставить старый session.db, MAX на шаге 2FA отвечает
        # «Must be NEW session [proto.state]» (переиспользование несвежей сессии) —
        # клиент застревал в цикле «пришлите пароль ещё раз».
        wd = max_adapter.account_work_dir(account_id)
        try:
            import shutil
            shutil.rmtree(wd, ignore_errors=True)
        except Exception:
            pass
        source_ids = set(await self._source_ids(tenant_id, Platform.max)) if is_source else set()
        ma = max_adapter.MaxAccount(
            account_id, phone, wd,
            on_request=self._make_callback(tenant_id),
            source_ids=source_ids,
            on_activity=self._activity_hook(tenant_id, Platform.max),
        )
        self._max_logins[account_id] = ma
        self._acc_tenant[account_id] = tenant_id
        return await ma.begin()

    def account_live(self, account_id: int, platform) -> bool:
        """РЕАЛЬНО ли аккаунт сейчас работает у движка (а не «active» в БД).

        Разбор 09.08. Экран «📊 Статус» печатал `account.status.value` — флаг из
        базы. У MAX-аккаунта 1 (+79055535869) в базе стояло active, а сессии
        pymax на диске не было вовсе (`max_cache/1` отсутствует), и
        `_start_tenant_max` молча пропускал его строкой `if not os.path.exists(
        session.db): continue`. Владелец видел «MAX +79055535869 — active»,
        считал канал рабочим и не понимал, почему по нему ничего не уходит.
        Молчаливый пропуск + врущий экран — вместе давали неотлаживаемую тишину.
        Теперь «Статус» спрашивает движок, а не базу.

        MAX — ПРОВЕРКА ПО .started, А НЕ ПО ЧЛЕНСТВУ В СЛОВАРЕ (разбор 17.08,
        жалоба «постоянно макс отключается, не держит связь»). MAX рвёт даже
        здоровое соединение примерно раз в 5 минут; воркер тогда сам чинится
        (см. MaxAccount._run), но пока чинится — недолго, но НЕ 0 секунд —
        реестр не должен врать «жив», а самопроверка обязана заметить зависший
        случай и пересоздать воркер, а не проходить мимо строкой `acc.id in
        self._max_workers`. Раньше проверялось только присутствие ключа: аккаунт,
        попавший в словарь один раз, считался живым НАВСЕГДА, даже после того
        как клиент внутри умер и не поднялся сам — self-heal и уведомление
        владельца по нему больше не срабатывали никогда, до следующего полного
        рестарта процесса."""
        if platform == Platform.max:
            w = self._max_workers.get(account_id)
            return w is not None and w.started
        if platform == Platform.telegram:
            return account_id in self._tg_workers
        if platform == Platform.whatsapp:
            return account_id in self._wa_workers
        return False

    async def _pick_lead_max_worker(self, tenant_id: int):
        """Выбрать MAX-воркер тенанта для лидогенерации/рассылки — ОДИН и тот же
        способ для max_import_leads и max_run_lead_pipeline, чтобы импорт и
        реальная отправка гарантированно шли с одного и того же номера.

        Разбор 06.08 («почему рассылка ушла не с моего аккаунта, а с аккаунта
        менеджера Игоря»): раньше тут был `for acc_id, tid in self._acc_tenant.
        items(): if tid == tenant_id ...: break` — брался ПЕРВЫЙ попавшийся живой
        MAX-воркер тенанта в порядке словаря в памяти. Для тенанта с ОДНИМ
        MAX-номером это работало правильно по счастливой случайности. Но у
        тенанта 1 («Моя контора») их ДВА (+79055535869 и +79152318888) — и код
        мог молча уйти с любого, независимо от того, чей это на самом деле
        личный номер.

        Возвращает (worker, error). Правила:
          - ни одного живого MAX-аккаунта у тенанта — ошибка с понятным текстом;
          - есть ЯВНЫЙ выбор владельца (/leads_account) — используем ТОЛЬКО его.
            Если выбранный номер сейчас не в сети — ОШИБКА, а не тихий откат на
            другой живой: явный выбор владельца приоритетнее и не подменяется
            без его ведома (иначе это ровно тот же баг заново — рассылка ушла
            бы не с того номера, просто по другой причине);
          - явного выбора нет и живой ровно один — используем его, вопросов нет;
          - явного выбора нет и живых несколько — неоднозначность, ошибка со
            списком живых номеров и подсказкой выбрать."""
        # РАССЫЛКА ИДЁТ С НОМЕРОВ ВЛАДЕЛЬЦА СЕРВИСА, а не конторы (просьба 10.08:
        # «нужно, чтобы я авторизовывался под своими номерами и делал рассылку с
        # моих номеров»). Контакты собираются из чатов конторы-клиента, но пишет
        # этим людям владелец сервиса — от своего лица и о своём продукте.
        # Клиент к этой переписке отношения не имеет, и его номер тут не при чём.
        #
        # Если служебная контора ещё не заведена или её MAX не в сети — работаем
        # по-старому, с номера самой конторы: так ведёт себя клиент, который
        # рассылает собственным лидам, и ломать этот случай нельзя.
        # Закреплённый владельцем номер — ССЫЛКА на существующий аккаунт, чей бы
        # тенант им ни владел (см. repo.set_lead_sender). Требовать привязать тот
        # же номер второй раз в «служебную контору» было нельзя: в мессенджере на
        # номер приходится одно связанное устройство, и вторая привязка выбила бы
        # рабочую сессию, сломав рассылку заявок этой конторы.
        async with get_session() as s:
            sender = await repo.get_lead_sender(s, Platform.max)
        if sender is not None:
            w = self._max_workers.get(sender.id)
            if w is not None:
                return w, None
            return None, (f"ваш MAX-номер {sender.phone} сейчас не в сети — войдите "
                          f"в него в главном боте: «👥 Контакты и рассылка» → "
                          f"«📱 Подключить аккаунт»")
        live = {acc_id: w for acc_id, tid in self._acc_tenant.items()
                for w in [self._max_workers.get(acc_id)] if tid == tenant_id and w is not None}
        if not live:
            return None, "нет живого MAX-аккаунта у этого тенанта — сначала подключите MAX"
        async with get_session() as s:
            chosen = await repo.get_lead_outreach_account_id(s, tenant_id)
        if chosen is not None:
            if chosen in live:
                return live[chosen], None
            async with get_session() as s:
                acc = await s.get(Account, chosen)
            label = acc.phone if acc else f"id={chosen}"
            return None, (f"выбранный для рассылки номер ({label}) сейчас не в сети "
                          f"— переподключите его или выберите другой командой /leads_account")
        if len(live) == 1:
            return next(iter(live.values())), None
        async with get_session() as s:
            accs = await repo.list_accounts(s, tenant_id, Platform.max)
        phones = ", ".join(f"{a.phone} (id={a.id})" for a in accs if a.id in live)
        return None, (f"у этого кабинета подключено несколько MAX-номеров ({phones}) "
                      f"— непонятно, с какого слать. Выберите командой /leads_account")

    async def max_import_leads(self, tenant_id: int, since_days: int = 30,
                               limit_per_chat: int = 300) -> dict:
        """Лидогенерация (просьба 06.08): пройти по MAX-чатам спецтехники этого
        тенанта и запомнить, КТО в них САМ пишет — потенциальный клиент нашего
        сервиса рассылки (не заявка на технику). ТОЛЬКО читает историю и
        сохраняет в БД (repo.upsert_max_lead) — никому ничего не отправляет.
        Использует УЖЕ ЖИВОЙ MAX-воркер тенанта (не создаёт новый логин —
        второй параллельный pymax-клиент на тот же номер устроил бы войну
        сессий, см. repo.PhoneBusy)."""
        worker, err = await self._pick_lead_max_worker(tenant_id)
        if worker is None:
            return {"error": err}
        async with get_session() as s:
            groups = await repo.list_groups(s, tenant_id, Platform.max)
        chats = [g for g in groups if not g.is_blacklist and not g.is_crew]
        new_count = 0
        seen_count = 0
        chats_scanned = 0
        errors = []
        for g in chats:
            try:
                senders = await worker.fetch_senders(g.group_id, since_days=since_days,
                                                      limit=limit_per_chat)
            except Exception as e:
                errors.append(f"{g.title or g.group_id}: {e}")
                continue
            chats_scanned += 1
            async with get_session() as s:
                for row in senders:
                    is_new = await repo.upsert_max_lead(
                        s, tenant_id, row["uid"], row.get("name", ""),
                        g.group_id, g.title, row.get("sample_text", ""),
                        row.get("msg_count", 1))
                    if is_new:
                        new_count += 1
                    else:
                        seen_count += 1
        return {"chats_scanned": chats_scanned, "chats_total": len(chats),
                "new_leads": new_count, "already_known": seen_count, "errors": errors}

    async def import_leads_all(self, tenant_id: int, since_days: int = 30,
                               limit_per_chat: int = 300) -> dict:
        """СБОР ЛИДОВ ПО ВСЕМ ТРЁМ МЕССЕНДЖЕРАМ И ВСЕМ АККАУНТАМ КОНТОРЫ.

        Просьба владельца 10.08: «люди подключают свои аккаунты, раз в день
        делается выгрузка тех, кто присылал сообщения в чаты, и складывается в
        одну таблицу — с каждого аккаунта».

        Отличие от max_import_leads (тот остаётся для совместимости и для
        рассылки): здесь идём по КАЖДОМУ живому аккаунту, а не по одному
        выбранному, и по всем платформам сразу.

        Разница между каналами непреодолима и заложена в поведение:
          • MAX и Telegram — читаем историю чатов, поэтому лиды появляются
            сразу и «задним числом» за since_days;
          • WhatsApp — истории нет (Baileys её не отдаёт), воркер копит авторов
            в реальном времени, и здесь мы просто забираем накопленное. Значит
            база по WhatsApp растёт со дня подключения, а не задним числом.

        Ничего никому не отправляет — только читает и складывает в таблицу.
        Чаты ЧС и экипажа исключены: там сидят не потенциальные клиенты.
        """
        stats = {"new": 0, "known": 0, "chats": 0, "accounts": 0,
                 "by_platform": {}, "errors": []}
        for platform in (Platform.max, Platform.telegram, Platform.whatsapp):
            workers = self._tenant_workers_all(self._pool_for(platform), tenant_id)
            if not workers:
                continue
            async with get_session() as s:
                groups = await repo.list_groups(s, tenant_id, platform)
            chats = [g for g in groups
                     if not g.is_blacklist and not g.is_crew and not g.disabled]
            p_new = 0
            for acc_id, worker in workers:
                stats["accounts"] += 1
                if platform == Platform.whatsapp:
                    # Один заход на аккаунт: авторы уже накоплены воркером по
                    # всем чатам, ходить по группам нечего и незачем.
                    try:
                        senders = await worker.fetch_senders()
                    except Exception as e:
                        stats["errors"].append(f"WhatsApp acc={acc_id}: {e}")
                        continue
                    known_chats = {g.group_id: g for g in chats}
                    async with get_session() as s:
                        for row in senders:
                            chat = known_chats.get(row.get("chat", ""))
                            if row.get("chat") and chat is None:
                                continue     # писал в чате, который не наш рабочий
                            is_new = await repo.upsert_max_lead(
                                s, tenant_id, row["uid"], row.get("name", ""),
                                row.get("chat", ""), chat.title if chat else "",
                                row.get("sample_text", ""), row.get("msg_count", 1),
                                platform=platform, account_id=acc_id,
                                phone=row.get("phone", ""), username=row.get("username", ""))
                            p_new += 1 if is_new else 0
                            stats["new" if is_new else "known"] += 1
                    continue

                for g in chats:
                    try:
                        senders = await worker.fetch_senders(
                            g.group_id, since_days=since_days, limit=limit_per_chat)
                    except Exception as e:
                        # Чат не прочитан (кикнули, нет прав) — это НЕ «там никто
                        # не писал», и молча показывать 0 нельзя.
                        stats["errors"].append(f"{g.title or g.group_id}: {e}")
                        continue
                    stats["chats"] += 1
                    async with get_session() as s:
                        for row in senders:
                            is_new = await repo.upsert_max_lead(
                                s, tenant_id, row["uid"], row.get("name", ""),
                                g.group_id, g.title, row.get("sample_text", ""),
                                row.get("msg_count", 1),
                                platform=platform, account_id=acc_id,
                                phone=row.get("phone", ""), username=row.get("username", ""))
                            p_new += 1 if is_new else 0
                            stats["new" if is_new else "known"] += 1
                    # Пауза между чатами: чтение истории десятков групп подряд —
                    # заметная нагрузка на мессенджер, спешить некуда.
                    await asyncio.sleep(1)
            if p_new:
                stats["by_platform"][platform.value] = p_new
        return stats

    async def daily_lead_harvest(self) -> dict:
        """Суточный обход: собрать лидов у КАЖДОЙ конторы и отчитаться.

        ОТЧЁТ УХОДИТ ВЛАДЕЛЬЦУ СЕРВИСА, а не клиентам. Раньше каждая контора
        получала к себе в кабинет «👥 Собрал новые контакты из рабочих чатов»
        со ссылкой на «👥 База контактов» — кнопку, которая клиенту закрыта
        гейтом «только владелец сервиса» (tests/test_admin_only_leads.py). То
        есть клиент видел ежедневный отчёт о чужом инструменте и совет нажать
        недоступное. Просьба владельца 13.08 — убрать из кабинетов.

        И не по письму на контору, а ОДНОЙ сводкой: адресат теперь один человек,
        а конторы растут — иначе он получал бы по сообщению за каждого клиента.
        """
        async with get_session() as s:
            tenants = await repo.all_active_tenants(s)
        titles = {"max": "MAX", "telegram": "Telegram", "whatsapp": "WhatsApp"}
        solo = not config.ADMIN_TG_IDS      # одиночный режим: клиент сам себе хозяин
        total_new = 0
        rows: list[str] = []
        for t in tenants:
            try:
                st = await self.import_leads_all(t.id)
            except Exception as e:
                log.warning("суточный сбор лидов, тенант %s: %s", t.id, e)
                continue
            if not st["new"]:
                continue          # молчим, когда сообщать нечего
            total_new += st["new"]
            async with get_session() as s:
                by_pf = await repo.count_leads_by_platform(s, t.id)
                all_leads = await repo.list_max_leads(s, t.id)
            found = ", ".join(f"{titles.get(k, k)} +{v}"
                              for k, v in st["by_platform"].items()) or "—"
            base = ", ".join(f"{titles.get(k, k)} {v}" for k, v in sorted(by_pf.items()))
            log.info("tenant %s: суточный сбор лидов — новых %d (%s)", t.id, st["new"], found)
            if solo:
                # Одиночный режим: адресат — он же владелец конторы, пишем как раньше.
                self._spawn(self._send_plain_report(
                    t.id,
                    f"👥 Собрал новые контакты из рабочих чатов: {st['new']}\n"
                    f"Откуда: {found}\n"
                    f"Всего в базе: {len(all_leads)} ({base})\n\n"
                    f"Выгрузить таблицей: «📈 Статистика» → «👥 База контактов»."))
            else:
                # _html: название конторы вводит человек, а главный бот шлёт с
                # parse_mode=HTML — «ООО <Спецтех>» сделал бы разметку невалидной,
                # и сводка не ушла бы вообще (та же грабля, что в send_lead_digest).
                rows.append(f"• {_html(t.company_name or ('контора #' + str(t.id)))}: "
                            f"+{st['new']} ({found}) — всего {len(all_leads)}")
        if rows:
            # Раздел назван как В ГЛАВНОМ боте («👥 Контакты и рассылка»), а не как
            # в кабинете: сводка теперь приходит сюда, и подсказка должна вести
            # туда, где кнопка действительно есть.
            await self._dm_service_owner(
                f"👥 Новые контакты из рабочих чатов за сутки: {total_new}\n\n"
                + "\n".join(rows)
                + "\n\nВыгрузка и рассылка — «👥 Контакты и рассылка» в этом боте.")
        return {"tenants": len(tenants), "new_leads": total_new}

    async def send_lead_digest(self, tenant_id: int) -> dict:
        """СУТОЧНЫЙ ДАЙДЖЕСТ ВЛАДЕЛЬЦУ: файл с базой контактов + кнопка «разослать».

        Просьба владельца 10.08: «пусть выгрузка идёт раз в день, с подтверждением
        раскида от моего лица через главного бота».

        До этого вечерний планировщик звал _lead_pipeline_reported, и тот
        рассылал оффер САМ, никого не спрашивая. Теперь без нажатия кнопки не
        уходит ни одного сообщения: холодная рассылка от своего лица — не то
        действие, которое сервис вправе делать за человека молча.

        Пишем в ГЛАВНОГО бота (там владелец сервиса), а если он не поднят
        (REGISTRAR_BOT_TOKEN пуст — рабочий режим «только кабинет») — в кабинет.
        """
        import datetime as _d
        from aiogram.types import BufferedInputFile, InlineKeyboardMarkup, InlineKeyboardButton

        day_ago = _d.datetime.now(_d.timezone.utc) - _d.timedelta(days=1)
        async with get_session() as s:
            t = await repo.get_tenant(s, tenant_id)
            leads = await repo.list_max_leads(s, tenant_id)
            fresh = await repo.count_new_leads_since(s, tenant_id, day_ago)
            by_pf = await repo.count_leads_by_platform(s, tenant_id)
            uncontacted = await repo.list_max_leads(s, tenant_id, only_uncontacted=True)
            cap = await repo.get_lead_daily_cap(s, tenant_id)
        if not leads:
            return {"skipped": "база контактов пуста"}

        titles = {"max": "MAX", "telegram": "Telegram", "whatsapp": "WhatsApp"}
        base = " · ".join(f"{titles.get(k, k)} {v}" for k, v in sorted(by_pf.items()))
        ready = min(len(uncontacted), cap)
        # Название конторы вводит человек, а сообщение уходит с parse_mode=HTML:
        # «ООО <Спецтех>» без экранирования сделал бы разметку невалидной, и
        # Telegram отказал бы в отправке — владелец просто не получил бы дайджест.
        company = _html((t.company_name if t else "") or "")
        text = (
            f"📊 <b>Контакты за сутки{(' — ' + company) if company else ''}</b>\n\n"
            f"Новых за сутки: <b>{fresh}</b>\n"
            f"Всего в базе: <b>{len(leads)}</b> ({base})\n"
            f"Ещё не писали: <b>{len(uncontacted)}</b>\n\n"
        )
        rows = []
        if ready > 0:
            text += (f"Разослать им предложение <b>от вашего лица</b>? "
                     f"Уйдёт до {ready} сообщений с паузами 30–90 секунд.\n\n"
                     f"<i>Без нажатия кнопки ничего не отправляется.</i>")
            rows = [[InlineKeyboardButton(text=f"✅ Разослать ({ready})",
                                          callback_data=f"leadsend:{tenant_id}")],
                    [InlineKeyboardButton(text="❌ Не сегодня",
                                          callback_data=f"leadskip:{tenant_id}")]]
        else:
            text += "Новых адресатов для рассылки нет — всем из базы уже писали."

        data = repo.leads_to_xlsx(leads)
        fname = f"kontakty_{_d.date.today().strftime('%d_%m')}.xlsx"
        markup = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None

        # ПОЛУЧАТЕЛЬ — ВЛАДЕЛЕЦ СЕРВИСА, а не владелец конторы.
        #
        # Раньше слали на t.owner_tg_id, то есть каждому клиенту — его выгрузку и
        # кнопку «Разослать». На живой базе 11.08 это означало: человек tg
        # 1981260522 получал файл на 1484 контакта и мог запустить холодную
        # рассылку, которая уходит с номера ВЛАДЕЛЬЦА СЕРВИСА (+79055535869).
        # Лидогенерация — инструмент продвижения самого сервиса, клиенту он не
        # принадлежит и в его кабинете ему делать нечего (просьба 11.08).
        admins = sorted(config.ADMIN_TG_IDS)
        # Кому: владельцу сервиса, если он объявлен. Иначе (одиночный режим —
        # клиент сам себе хозяин и рассылает собственным лидам) — владельцу конторы.
        recipient = admins[0] if admins else (int(t.owner_tg_id) if t and t.owner_tg_id else 0)
        try:
            from app.registrar.bot import get_main_bot
            main_bot = get_main_bot()
            if main_bot is not None and recipient:
                await main_bot.send_document(
                    recipient, BufferedInputFile(data, fname),
                    caption=text, reply_markup=markup)
                return {"sent_via": "main_bot", "new": fresh,
                        "total": len(leads), "ready": ready}
        except Exception as e:
            log.warning("дайджест лидов через главного бота (тенант %s): %s",
                        tenant_id, e)

        if admins:
            # В кабинет НЕ падаем: там сидит клиент, а дайджест не для него.
            return {"error": "главный бот не поднят — дайджест не доставлен"}

        # Одиночный режим: фолбэк в кабинет владельца конторы — он же адресат.
        try:
            from app.tenant.runner import RUNNER
            sent = await RUNNER.send_document_to_owner(
                tenant_id, data, fname, text, markup)
            if sent:
                return {"sent_via": "cabinet", "new": fresh,
                        "total": len(leads), "ready": ready}
        except Exception as e:
            log.warning("дайджест лидов через кабинет (тенант %s): %s", tenant_id, e)
        return {"error": "не удалось доставить дайджест владельцу"}

    async def daily_lead_digest_all(self) -> dict:
        """Раз в сутки: прислать владельцу каждой конторы выгрузку контактов с
        кнопкой подтверждения рассылки.

        Сам сбор здесь НЕ запускаем: он уже отработал сегодня отдельной суточной
        задачей (daily_lead_harvest), которая привязана к смене календарного дня,
        а не к вечернему часу — иначе на выключаемом на ночь компьютере сбор не
        случался бы вовсе. Планировщик гарантирует, что сбор идёт раньше.
        """
        async with get_session() as s:
            tenants = await repo.all_active_tenants(s)
        ok = 0
        for t in tenants:
            try:
                res = await self.send_lead_digest(t.id)
                if res.get("sent_via"):
                    ok += 1
            except Exception as e:
                log.warning("суточный дайджест лидов, тенант %s: %s", t.id, e)
        log.info("суточный дайджест лидов разослан %d владельцам", ok)
        return {"tenants": len(tenants), "delivered": ok}

    # Конторы, по которым рассылка лидам идёт ПРЯМО СЕЙЧАС. Защита от двойного
    # нажатия: снятие клавиатуры происходит уже после старта, и два быстрых тапа
    # (или тап с двух устройств) успевали запустить пайплайн дважды — человек
    # получил бы холодное сообщение два раза подряд, а номер — двойной риск бана.
    _lead_running: set = set()

    async def max_run_lead_pipeline(self, tenant_id: int) -> dict:
        if tenant_id in self._lead_running:
            return {"skipped": "рассылка по этой компании уже идёт прямо сейчас"}
        self._lead_running.add(tenant_id)
        try:
            return await self._max_run_lead_pipeline(tenant_id)
        finally:
            self._lead_running.discard(tenant_id)

    async def _max_run_lead_pipeline(self, tenant_id: int) -> dict:
        """Просьба 06.08 (авто-оффер лидам): подтянуть свежих лидов из MAX-чатов
        спецтехники и отправить оффер НЕБОЛЬШОЙ пачке ещё не законтаченных, с
        паузами между сообщениями. Малыми порциями — сознательно, чтобы не
        повторить блокировку WhatsApp 06.08 (та была вызвана как раз слишком
        частыми автоматическими соединениями; здесь тот же риск, только для
        холодных личных сообщений на MAX — умеренный объём снижает шанс
        попасть под анти-спам).

        Лимит — ПО СЧЁТЧИКУ реально отправленных СЕГОДНЯ (repo.count_leads_
        contacted_today), не по флагу «уже запускали». Раньше был именно флаг —
        и он выставлялся ДАЖЕ если все отправки в заходе провалились: владелец
        жал /leads_send_now второй раз в тот же день (после сбоя первого захода)
        и получал молчаливый отказ «уже отправляли», хотя реально не ушло НИ
        ОДНОГО сообщения (просьба 06.08: «не вижу, чтобы он раскидывал это»).
        Счётчик же честно позволяет ДОСЫЛАТЬ остаток дневного лимита сколько
        угодно раз за день — вручную командой или по расписанию в 22:00 — пока
        не исчерпан cap, и не даёт превысить его суммарно за все заходы.

        Выключается тумблером repo.set_lead_outreach_enabled без правки кода."""
        import random
        async with get_session() as s:
            if not await repo.is_lead_outreach_enabled(s, tenant_id):
                # Текст видит владелец в ГЛАВНОМ боте (панель контактов), а
                # /leads_resume объявлена только в кабинет-ботах клиентов —
                # раньше подсказка вела в тупик «Не понял команду» (18.08).
                # Показываем то действие, которое доступно на этом же экране.
                return {"skipped": "рассылка остановлена — включите кнопкой "
                                   "«▶️ Включить рассылку» ниже"}
            cap = await repo.get_lead_daily_cap(s, tenant_id)
            sent_today = await repo.count_leads_contacted_today(s, tenant_id)
            remaining_today = cap - sent_today
            if remaining_today <= 0:
                return {"skipped": f"дневной лимит ({cap}) уже исчерпан на сегодня "
                                   f"— останется на завтра"}
            offer_text = await repo.get_lead_offer_text(s)

        import_res = await self.max_import_leads(tenant_id)
        if import_res.get("error"):
            import_res = {"error_soft": import_res["error"]}   # MAX мог не подняться

        # ОТПРАВИТЕЛИ ПО КАЖДОЙ ПЛАТФОРМЕ. Раньше рассылка умела только MAX, и
        # 1250 собранных телеграмных контактов были недостижимы. Теперь берём
        # закреплённый владельцем номер каждой платформы; лид получает сообщение
        # ТОЙ платформой, где его нашли — писать телеграмному человеку в MAX
        # некуда, у него там нет аккаунта.
        senders: dict = {}
        errors: list[str] = []
        worker, err = await self._pick_lead_max_worker(tenant_id)
        if worker is not None:
            senders[Platform.max] = worker
        elif err:
            errors.append(f"MAX: {err}")
        async with get_session() as s:
            tg_sender = await repo.get_lead_sender(s, Platform.telegram)
        if tg_sender is not None:
            w = self._tg_workers.get(tg_sender.id)
            if w is not None:
                senders[Platform.telegram] = w
            else:
                errors.append(f"Telegram: номер {tg_sender.phone} не в сети")
        # WhatsApp — просьба 17.08: раньше вообще не участвовал в рассылке лидам
        # (send_dm у wa_adapter не было), хотя WA собирает лидов не хуже MAX/TG
        # (см. fetch_senders в wa_adapter.py). Тот же паттерн выбора закреплённого
        # номера, что у Telegram/MAX.
        async with get_session() as s:
            wa_sender = await repo.get_lead_sender(s, Platform.whatsapp)
        if wa_sender is not None:
            w = self._wa_workers.get(wa_sender.id)
            if w is not None:
                senders[Platform.whatsapp] = w
            else:
                errors.append(f"WhatsApp: номер {wa_sender.phone} не в сети")
        if not senders:
            return {"error": "; ".join(errors) or
                    "нет ни одного подключённого номера для рассылки"}

        from app.tenant import runner as _runner
        bot_link = (f"https://t.me/{_runner.MAIN_BOT_USERNAME}"
                   if _runner.MAIN_BOT_USERNAME else "")
        text_template = offer_text.replace("{bot}", bot_link)

        async with get_session() as s:
            # СНАЧАЛА САМЫМ АКТИВНЫМ. Дневной лимит съедают первые в списке, и
            # раньше это были просто свежие контакты. Тот, кто пишет в чатах
            # каждый день, страдает от ручной рассылки сильнее и откликается
            # охотнее — решение владельца 11.08.
            all_leads = await repo.list_max_leads(s, tenant_id, only_uncontacted=True,
                                                  by_activity=True)
            # ВТОРОЕ КАСАНИЕ. Человек прочитал холодное сообщение и забыл —
            # напомнить о себе нам сейчас нечем, контакт закрывается навсегда
            # после одного письма. Тем, кому писали давно и кто не ответил,
            # уходит другой текст (не повтор первого). Идут они ПОСЛЕ новых:
            # свежий контакт всегда ценнее напоминания.
            # 0 дней = выключено, и сейчас именно так — поведение не меняется.
            second_days = await repo.get_second_touch_days(s)
            second_text = await repo.get_second_touch_text(s) if second_days else ""
            second_leads = await repo.leads_for_second_touch(s, tenant_id, second_days)
            second_ids = {l.id for l in second_leads}
            all_leads = list(all_leads) + list(second_leads)
        # Боты в рассылку не идут: ответа от них не будет, а дневной лимит они
        # съедят — и тем вернее, что пишут в чатах чаще людей (см. looks_like_bot).
        skipped_bots = [l for l in all_leads
                        if repo.looks_like_bot(l.display_name, l.username)]
        if skipped_bots:
            log.info("tenant %s: пропущено ботов в рассылке: %d", tenant_id, len(skipped_bots))
        all_leads = [l for l in all_leads if l not in skipped_bots]
        # ПОРОГ АКТИВНОСТИ (просьба 18.08 «10+ — вот давай им рассылать»).
        # Из 2315 контактов у тенанта 3 больше половины написали в чат ровно
        # один раз — это случайные прохожие, а не участники рынка. Отсекаем их
        # и шлём тем, кто реально работает: качество аудитории выше, а объём
        # в разы меньше — меньше шансов упереться в ограничение мессенджера на
        # холодную личку. Второе касание порогом НЕ режем: тем людям мы уже
        # писали, они прошли отбор в прошлый раз.
        async with get_session() as s:
            min_msgs = await repo.get_lead_min_msgs(s, tenant_id)
        if min_msgs > 0:
            before = len(all_leads)
            all_leads = [l for l in all_leads
                         if l.id in second_ids or (l.msg_count or 0) >= min_msgs]
            log.info("tenant %s: порог активности %d+ сообщений — осталось %d из %d",
                     tenant_id, min_msgs, len(all_leads), before)
        # Берём только тех, кому ФИЗИЧЕСКИ есть чем написать: платформа
        # подключена, и у человека есть адрес (у Telegram — обязательно @ник,
        # по числовому id незнакомцу отправить нельзя, см. send_dm).
        leads = [l for l in all_leads
                 if l.platform in senders
                 and (l.platform != Platform.telegram or l.username)]
        batch = leads[:remaining_today]
        sent = failed = 0
        dead_platforms: set = set()
        # Пауза между отправками — per-tenant (см. repo.get_lead_dm_pause,
        # /leads_pause_dm). Если self.LEAD_DM_PAUSE переопределён МИМО дефолта
        # класса (30, 90) — это тестовый escape hatch (test_lead_digest.py и
        # др. ставят (0, 0)/(0.05, 0.05) на ENGINE напрямую) — уважаем его как
        # есть, в БД за паузой не лезем. Иначе — реальный прогон, берём
        # настройку ЭТОГО тенанта, чтобы разгон темпа одному кабинету не
        # задевал чужие (Аркону).
        pause_range = self.LEAD_DM_PAUSE
        if pause_range == (30, 90):
            async with get_session() as s:
                pause_range = await repo.get_lead_dm_pause(s, tenant_id)
        for i, lead in enumerate(batch):
            if lead.platform in dead_platforms:
                continue        # эта платформа уже упёрлась в лимит аккаунта
            # {personal} — на РЕАЛЬНЫХ данных этого лида (msg_count, chat), не
            # одна и та же фраза всем: активному автору текст другой, чем
            # разовому (просьба 06.08). Если владелец сам поправил текст через
            # /lead_offer и убрал плейсхолдер — .replace() просто ничего не найдёт.
            # Приветствие БЕЗ названия чата и разное у разных людей (правка
            # владельца 11.08). Ключ выбора — id лида, чтобы одному человеку
            # всегда доставалась одна и та же фраза.
            if lead.id in second_ids:
                # Напоминание — свой текст, без приветствия «вижу вас в чатах»:
                # мы этому человеку уже писали, и повторять знакомство глупо.
                text = second_text.replace("{bot}", bot_link).replace("{personal}", "")
            else:
                personal = repo.lead_hello(lead.msg_count,
                                           lead.external_id or lead.display_name)
                text = text_template.replace("{personal}", personal)
            peer = (("@" + lead.username) if lead.platform == Platform.telegram
                    else lead.external_id)
            try:
                ok = await senders[lead.platform].send_dm(peer, text)
            except Exception as e:
                # Ограничение НА АККАУНТ (FloodWait/PeerFlood): продолжать нельзя,
                # иначе следующий шаг — блокировка номера. Гасим эту платформу
                # до завтра, остальные продолжают работать.
                dead_platforms.add(lead.platform)
                errors.append(f"{lead.platform.value}: {e}")
                log.warning("рассылка лидам остановлена по %s: %s", lead.platform.value, e)
                # СРАЗУ СКАЗАТЬ ВЛАДЕЛЬЦУ (просьба 18.08: «если есть проблема в
                # рассылке лидам — пусть пишет»). Раньше это оставалось только в
                # логе: рассылка тихо вставала после первых сообщений, а человек
                # видел лишь то, что «почему-то всего 8 отправок» — и причину
                # приходилось искать по логам вручную.
                pf_ru = {"telegram": "Telegram", "max": "MAX",
                         "whatsapp": "WhatsApp"}.get(
                             getattr(lead.platform, "value", str(lead.platform)),
                             str(lead.platform))
                self._spawn(self._dm_service_owner(
                    f"⚠️ <b>Рассылка контактам остановлена по {_html(pf_ru)}</b>\n\n"
                    f"Отправлено до остановки: <b>{sent}</b>\n"
                    f"Причина: {_html(str(e)[:200])}\n\n"
                    "Это ограничение самого мессенджера на аккаунт-отправитель, "
                    "не сбой сервиса. Остальные каналы продолжают работать. "
                    "Продолжим со следующего запуска."))
                continue
            if ok:
                sent += 1
                async with get_session() as s:
                    await repo.mark_lead_contacted(s, lead.id)
            else:
                failed += 1
            if i < len(batch) - 1:
                # Пауза между ЛИЧНЫМИ сообщениями незнакомым людям — заметно
                # осторожнее, чем между рассылками в уже открытые групповые чаты
                # (там 3-8с): холодная личка — более чувствительный анти-спам сигнал.
                await asyncio.sleep(random.uniform(*pause_range))

        by_pf: dict = {}
        for l in batch[:sent + failed]:
            k = l.platform.value if hasattr(l.platform, "value") else str(l.platform)
            by_pf[k] = by_pf.get(k, 0) + 1
        return {"errors": errors, "by_platform": by_pf,
                "import": import_res, "offers_sent": sent, "offers_failed": failed,
                "batch_size": len(batch), "daily_cap": cap}

    async def _lead_pipeline_reported(self, tenant_id: int) -> dict:
        """Суточный запуск лидогенерации + ОТЧЁТ владельцу о результате.

        Разбор 09.08. Раньше планировщик делал `self._spawn(self.max_run_lead_
        pipeline(tid))` и выбрасывал результат. Пайплайн же возвращает ошибку
        СЛОВАМИ, и именно она объясняла всё: у тенанта 1 два MAX-номера, явный
        выбор через /leads_account сделан не был, и каждый вечер приходил ответ
        «непонятно, с какого слать» — в никуда. С 06.08 по 09.08 не ушло ни
        одного оффера (179 лидов ждали в очереди), а владелец считал, что
        рассылка идёт. Молча падающая фоновая задача — это не работающая задача.

        Успех тоже сообщаем: человек должен видеть, что вечером что-то ушло, и
        сколько. Молчание в обе стороны — худший вариант."""
        try:
            res = await self.max_run_lead_pipeline(tenant_id)
        except Exception as e:
            log.exception("tenant %s: лидогенерация упала", tenant_id)
            self._spawn(self._send_plain_report(
                tenant_id, f"⚠️ Вечерняя рассылка предложений не выполнена: {e}"))
            return {"error": str(e)}
        if res.get("error"):
            self._spawn(self._send_plain_report(
                tenant_id,
                "⚠️ Вечерняя рассылка предложений НЕ отправлена.\n"
                f"Причина: {res['error']}"))
        elif res.get("offers_sent"):
            imp = res.get("import") or {}
            self._spawn(self._send_plain_report(
                tenant_id,
                f"📨 Разослано предложений: {res['offers_sent']}"
                + (f" (не доставлено: {res['offers_failed']})" if res.get("offers_failed") else "")
                + f".\nНовых контактов найдено за проход: {imp.get('new_leads', 0)}."))
        return res

    async def max_submit_code(self, account_id: int, code: str) -> tuple[str, str]:
        ma = self._max_logins.get(account_id)
        if not ma:
            return max_adapter.LoginStep.ERROR, "сессия логина истекла"
        step, err = await ma.submit_code(code)
        await self._max_finalize(account_id, step)
        return step, err

    async def max_submit_password(self, account_id: int, password: str) -> tuple[str, str]:
        ma = self._max_logins.get(account_id)
        if not ma:
            return max_adapter.LoginStep.ERROR, "сессия логина истекла"
        step, err = await ma.submit_password(password)
        await self._max_finalize(account_id, step)
        return step, err

    async def _max_finalize(self, account_id: int, step: str):
        """Логин MAX завершился успехом → переносим из _max_logins в рабочие."""
        if step == max_adapter.LoginStep.DONE:
            ma = self._max_logins.pop(account_id, None)
            if ma:
                self._max_workers[account_id] = ma
                # свой uid — сразу после логина: иначе до ближайшего рестарта заявки
                # этого менеджера некому было бы приписать
                await self._remember_self_uid(ma, account_id)
                tid = self._acc_tenant.get(account_id)
                if tid:
                    self._spawn(self.auto_import_on_connect(tid, Platform.max, account_id, fresh=True))

    async def _describe_sender(self, listener_acc_id, sender_uid) -> str:
        """Имя автора заявки (спрашиваем у аккаунта, который слушает чат-источник —
        он с ним в одной группе). Нужно, чтобы владелец в отчёте видел, КОГО
        подключить. Любая ошибка → пустая строка, отчёт просто будет без имени."""
        if not listener_acc_id or not sender_uid:
            return ""
        try:
            w = (self._max_workers.get(listener_acc_id)
                 or self._tg_workers.get(listener_acc_id))
            get = getattr(w, "describe_user", None) if w else None
            return (await get(sender_uid)) or "" if get else ""
        except Exception:
            return ""

    async def _remember_self_uid(self, worker, account_id: int) -> None:
        """Запомнить собственный user-id аккаунта в мессенджере. По нему движок узнаёт
        АВТОРА заявки в общем чате-источнике и рассылает от ЕГО лица. Сбой не должен
        мешать старту воркера — заявки просто пойдут по старой логике этого аккаунта."""
        try:
            get = getattr(worker, "own_uid", None)
            uid = await get() if get else None
            if uid:
                async with get_session() as s:
                    await repo.set_account_self_uid(s, account_id, str(uid))
        except Exception as e:
            log.warning("acc %s: не удалось определить свой uid (%s)", account_id, e)

    @staticmethod
    def _resolve_allowed(acc_mgr: dict, broadcast_all: bool, poster_acc,
                         sender_known: bool = True, fallback_acc=None):
        """От чьего ЛИЦА рассылать заявку. Возвращает (allowed_accs, drop_note, mgr):
          allowed_accs=None → во все чаты (broadcast_all ИЛИ в тенанте один менеджер);
          allowed_accs=set  → только аккаунты менеджера-АВТОРА заявки (его чаты);
          drop_note!=None    → НЕ рассылаем: автор ИЗВЕСТЕН, но его аккаунт не подключён,
                               а менеджеров несколько — слать в ЧУЖИЕ чаты нельзя;
          mgr                → менеджер, которому приписана заявка (для статистики).

        poster_acc — account_id ТОГО, КТО НАПИСАЛ заявку (совпадение sender_uid с
        self_uid подключённого аккаунта), или None если автор не опознан.
        sender_known — платформа вообще сообщила отправителя. Если НЕТ (WhatsApp,
        старые события), молча ронять заявку нельзя — работаем по прежней логике
        (аккаунт-слушатель fallback_acc), иначе рассылка тихо умрёт."""
        if broadcast_all:
            return None, None, (acc_mgr.get(poster_acc) if poster_acc else None)
        if poster_acc is not None:
            mgr = acc_mgr.get(poster_acc)
            if mgr is not None:
                # все аккаунты этого менеджера (его MAX+TG+WA) → «3 в каждом мессенджере»
                return {aid for aid, m in acc_mgr.items() if m == mgr}, None, mgr
            return {poster_acc}, None, None  # аккаунт без менеджера — шлём только им
        managers = {m for m in acc_mgr.values() if m is not None}
        if len(managers) <= 1:
            # один менеджер на весь тенант — однозначно, рассылаем во все его чаты
            return None, None, (next(iter(managers)) if managers else None)
        if not sender_known:
            # автора не сообщили: прежнее поведение — по аккаунту, который слушает чат
            mgr = acc_mgr.get(fallback_acc) if fallback_acc else None
            if mgr is not None:
                return {aid for aid, m in acc_mgr.items() if m == mgr}, None, mgr
            return None, None, None
        return None, (
            "⚠️ Заявку прислал тот, чей аккаунт НЕ подключён к боту — не могу разослать "
            "её от его лица и не отправляю в чужие чаты.\n"
            "Подключите аккаунт этого менеджера в кабинете («📱 Подключить аккаунт»), "
            "либо включите «рассылать во все чаты» в настройках рассылки, если так и нужно."
        ), None

    # ------------------------------ основной цикл ----------------------------
    async def handle_request(self, tenant_id: int, chat_id: int, message_id: int, text: str,
                              is_edit: bool = False, source_account_id: int | None = None,
                              sender_uid: str | None = None,
                              manager_tg_id: int | None = None, notify=None,
                              confirm: bool = False):
        """Разобрать заявку и разослать её.

        ОСНОВНОЙ ПУТЬ ЭТОГО ПРОДУКТА: менеджер пишет заявку ПРЯМО БОТУ в личку —
        тогда `manager_tg_id` = его Telegram-id, и рассылка идёт СТРОГО по его
        аккаунтам и его чатам. `notify` — async-функция, которой шлём человеку
        ответ прямо в бот (вместо отдельного чата отчётов).

        confirm=True (просьба 04.08) — посчитать группы (профильные/общие), но НЕ
        рассылать: план сохраняется в self._pending_plans и ждёт confirm_plan()
        по кнопке «✅ Разослать». confirm=False (по умолчанию, путь авто-пересылки
        из чата-источника — там подтверждать некому) — рассылает сразу, как раньше.

        Возвращает словарь-итог: {ok, planned, counts, reason} — бот показывает его
        отправителю сразу, не дожидаясь конца рассылки. При confirm=True — ещё и
        {plan_id, awaiting_confirm: True}, рассылка не началась."""
        cats = await self._load_cat_refs(tenant_id)
        res = routing.route(text, cats)
        if res is None:
            if notify:
                await notify(
                    "Это не заявка — я рассылаю только сообщения с тегом.\n\n"
                    "Напишите так:\n"
                    "#заявка Экскаватор-погрузчик на завтра, Одинцово, 2 смены, 89261112233\n\n"
                    "Или нажмите «📢 Разослать заявку» — я задам вопросы сам.")
            return {"ok": False, "planned": 0, "counts": {}, "reason": "no_tag"}

        # ТИХИЕ ЧАСЫ. Ночью заявка не уходит в чаты: люди спят, откликов всё
        # равно не будет, а раздражение и жалобы на номер копятся — за ночной
        # шум чаще всего и прилетает блокировка. Заявку не теряем: кладём в
        # очередь и рассылаем сами, как только начнётся рабочее окно.
        # Правки уже разосланной заявки сюда не попадают (is_edit ниже), и
        # выключено это по умолчанию (quiet_from == quiet_to).
        if not is_edit:
            try:
                async with get_session() as s:
                    q_from, q_to = await repo.get_quiet_hours(s, tenant_id)
                    if repo.in_quiet_hours(q_from, q_to):
                        when = repo.next_send_time(q_to)
                        await repo.add_delayed_request(
                            s, tenant_id, chat_id, message_id, text,
                            send_after=when, manager_tg_id=manager_tg_id,
                            source_account_id=source_account_id)
                        local = when + _dt.timedelta(hours=repo.QUIET_TZ_OFFSET_HOURS)
                        msg = (f"🌙 Сейчас тихие часы ({q_from:02d}:00–{q_to:02d}:00) — "
                               f"ночью заявки в чаты не уходят, чтобы не подводить "
                               f"номер под блокировку.\n\n"
                               f"Заявку сохранил, разошлю сам в {local:%H:%M}. "
                               f"Отменить: «📋 Отложенные».")
                        if notify:
                            await notify(msg)
                        else:
                            await self._send_plain_report(tenant_id, msg)
                        log.info("tenant %s: заявка msg_id=%s отложена до %s (тихие часы)",
                                 tenant_id, message_id, when)
                        return {"ok": True, "planned": 0, "counts": {},
                                "reason": "quiet_hours", "send_after": when}
            except Exception as e:
                # Сбой тихих часов не должен съедать заявку — рассылаем как обычно.
                log.warning("tenant %s: проверка тихих часов не удалась (%s) — "
                            "рассылаю сразу", tenant_id, e)

        # Правка сообщения-заявки, которое УЖЕ разослано: партнёры получили одну
        # версию, повторная рассылка через час унесёт им «то же самое ещё раз» + в
        # новые группы (курсор ротации сдвинулся). Диспетчер часто дописывает
        # правкой «ЗАКРЫТО» или меняет цену — второй заход только вредит.
        # ЗАКРЫТИЕ ЗАЯВКИ: диспетчер дописал правкой «закрыто/готово/✅» — помечаем
        # заявку закрытой в статистике (для аналитики «закрытые/незакрытые»).
        if is_edit and repo.looks_closed(text):
            try:
                async with get_session() as s:
                    if await repo.close_request(s, tenant_id, chat_id, message_id):
                        log.info("tenant %s: заявка msg_id=%s помечена ЗАКРЫТОЙ", tenant_id, message_id)
            except Exception as e:
                log.warning("tenant %s: не удалось закрыть заявку: %s", tenant_id, e)
            return  # закрытие не рассылаем повторно
        if is_edit and self._already_sent(tenant_id, chat_id, message_id):
            log.info("tenant %s: правка уже разосланной заявки msg_id=%s — повторно не рассылаю",
                     tenant_id, message_id)
            self._spawn(self._send_plain_report(
                tenant_id,
                "✏️ Заявку правили после рассылки — партнёрам ушла ПРЕЖНЯЯ версия.\n"
                "Если правка важная (закрыто / изменились цифры) — напишите об этом отдельным "
                "сообщением с тегом #заявка."))
            return
        # Тег без текста (например, к фото подписали только «#заявка») — рассылать
        # нечего. Раньше уходило ПУСТОЕ сообщение в сотни групп, а отчёт рапортовал
        # успех. Теперь предупреждаем в чат-отчётов и ничего не шлём.
        if not (res.clean_text or "").strip():
            log.info("tenant %s: заявка без текста msg_id=%s — не рассылаю", tenant_id, message_id)
            empty_msg = ("⚠️ В сообщении только тег, а текста заявки нет — рассылать нечего.\n"
                         "Напишите заявку одним сообщением вместе с тегом "
                         "(фото и файлы не пересылаются).")
            if notify:
                await notify(empty_msg)
            else:
                self._spawn(self._send_plain_report(tenant_id, empty_msg))
            return {"ok": False, "planned": 0, "counts": {}, "reason": "empty_text"}
        # ПОДПИСКА: без активной оплаты рассылку не ведём (раньше сервис продолжал
        # работать бесплатно бессрочно). Предупреждаем в чат-отчётов, но не чаще
        # раза в сутки, чтобы не спамить владельцу.
        async with get_session() as s:
            paid = await repo.subscription_active(s, tenant_id)
        if not paid:
            log.warning("tenant %s: подписка неактивна — заявка НЕ рассылается", tenant_id)
            sub_msg = ("⛔️ Подписка неактивна — заявки не рассылаются.\n"
                       "Продлите доступ в главном боте, и рассылка возобновится.")
            if notify:
                await notify(sub_msg)   # автору отвечаем ВСЕГДА, иначе он не поймёт молчание
            else:
                today = _dt.date.today()
                if self._sub_warned.get(tenant_id) != today:
                    self._sub_warned[tenant_id] = today
                    self._spawn(self._send_plain_report(tenant_id, sub_msg))
            return {"ok": False, "planned": 0, "counts": {}, "reason": "no_subscription"}
        # Блокируем ТОЛЬКО двойную доставку (то же сообщение 2 события за секунды).
        # Осознанный повтор заявки (позже) и заявку от ДРУГОГО менеджера НЕ режем
        # целиком — они рассылаются в ЧАТЫ, куда заявка ещё не попадала (ниже).
        dup, _notify = self._is_duplicate(tenant_id, message_id, res.clean_text,
                                          window_sec=DOUBLE_DELIVERY_SEC,
                                          source_chat_id=chat_id)
        if dup:
            log.info("tenant %s: двойная доставка msg_id=%s — не рассылаю", tenant_id, message_id)
            if notify:
                await notify("⚠️ Такая же заявка уже ушла только что — повторно не рассылаю.\n"
                             "Если нужно разослать ещё раз, измените текст (новый объект, "
                             "другие сроки) или подождите пару минут.")
            return {"ok": False, "planned": 0, "counts": {}, "reason": "duplicate"}
        names = ", ".join(c.name for c in res.matched) or "без типа → общие"
        log.info("tenant %s: ПОЙМАНА %s [%s] msg_id=%s", tenant_id, res.kind, names, message_id)
        # ── ОТ ЧЬЕГО ЛИЦА РАССЫЛАТЬ ──────────────────────────────────────────────
        # Заявку рассылаем от лица ТОГО, КТО ЕЁ НАПИСАЛ (по sender_uid — id автора в
        # чате-источнике), а НЕ от аккаунта-слушателя. Сопоставляем id автора с
        # self_uid подключённых аккаунтов → берём аккаунты именно ЕГО менеджера.
        # Решение считаем ДО _mark_sent: если рассылать некому — заявку не «сжигаем».
        async with get_session() as s:
            acc_mgr = await repo.account_manager_map(s, tenant_id)  # {acc_id: manager_tg_id}
            broadcast_all = await repo.get_broadcast_all(s, tenant_id)  # легаси-охват, тумблер убран из UI
            _t = await repo.get_tenant(s, tenant_id)
            owner_tg_id = _t.owner_tg_id if _t else None
            src_plat = None
            if source_account_id:
                _a = await s.get(Account, source_account_id)
                src_plat = _a.platform if _a else None
            poster_acc = (await repo.account_by_self_uid(s, tenant_id, sender_uid, platform=src_plat)
                          if sender_uid else None)

        async def _mgr_can_common(mgr_tg_id) -> bool:
            """Владелец может тег #общий всегда; менеджеру — только если владелец
            разрешил ИМЕННО ЕМУ (просьба 04.08: не общий тумблер на всю команду —
            «кто-то может ошибиться, кто-то нет», разрешение per-человека)."""
            if mgr_tg_id is None:
                return False
            if mgr_tg_id == owner_tg_id:
                return True
            async with get_session() as s2:
                return await repo.get_member_common_permission(s2, tenant_id, mgr_tg_id)

        # #общий (просьба 04.08): форсирует «во все чаты ВСЕХ менеджеров» ДЛЯ ЭТОЙ
        # ОДНОЙ заявки. Автора для проверки в ветке «через бот» знаем сразу
        # (manager_tg_id); в ветке автопересылки из чата-источника — только после
        # _resolve_allowed (там же и применяем).
        common_applied = False
        if manager_tg_id is not None:
            # Заявку написали БОТУ — автор известен точно, гадать не нужно.
            # Рассылаем строго его аккаунтами (если владелец не включил «во все чаты»
            # тумблером ИЛИ тегом #общий на этой заявке).
            source_mgr = manager_tg_id
            my_accs = {aid for aid, m in acc_mgr.items() if m == manager_tg_id}
            common_ok = res.common and await _mgr_can_common(manager_tg_id)
            mass = broadcast_all or common_ok
            common_applied = common_ok
            allowed_accs = None if mass else my_accs
            drop_note = None
            if not my_accs and not mass:
                msg = ("У вас не подключён ни один мессенджер, рассылать не с чего.\n"
                       "Нажмите «📱 Подключить аккаунт» и привяжите WhatsApp, MAX или Telegram — "
                       "заявки полетят по вашим чатам.")
                if notify:
                    await notify(msg)
                return {"ok": False, "planned": 0, "counts": {}, "reason": "no_accounts"}
        else:
            allowed_accs, drop_note, source_mgr = self._resolve_allowed(
                acc_mgr, broadcast_all, poster_acc,
                sender_known=bool(sender_uid), fallback_acc=source_account_id)
            if res.common and drop_note is None and await _mgr_can_common(source_mgr):
                allowed_accs = None
                common_applied = True
        if drop_note is not None:
            log.warning("tenant %s: заявка msg_id=%s от неопознанного отправителя uid=%s — "
                        "НЕ рассылаю (несколько менеджеров, аккаунт автора не подключён)",
                        tenant_id, message_id, sender_uid)
            # ИМЯ автора в отчёте: без него владелец не понимает, ЧЕЙ аккаунт подключать.
            who = await self._describe_sender(source_account_id, sender_uid)
            if who:
                drop_note = drop_note.replace("Заявку прислал тот, чей аккаунт",
                                              f"Заявку прислал {who} — его аккаунт")
            self._spawn(self._send_plain_report(tenant_id, drop_note))
            return
        # Помечаем сообщение как разосланное, чтобы правка того же сообщения через
        # час не запустила рассылку заново (см. проверку is_edit выше).
        self._mark_sent(tenant_id, chat_id, message_id)
        matched_ids = {c.id for c in res.matched}
        is_free = res.kind == "Свободная техника"
        # ЧС (жалоба/пробивка контрагента) уходит ТОЛЬКО в чаты чёрного списка.
        is_chs = res.kind == "ЧС"
        # #машинист ищет ЧЕЛОВЕКА: только такие сообщения попадают в чаты экипажа.
        is_crew_req = res.kind == "Машинист"
        # ЧАТ-УРОВНЕВЫЙ ДЕДУП: заранее исключаем чаты, куда ЭТА заявка уже ушла
        # (повтор менеджера / та же заявка от другого менеджера) — она пойдёт в
        # ДРУГИЕ чаты, а один чат её дважды не получит.
        used: set[str] = set(self._covered_chats(tenant_id, res.clean_text))
        counts: dict[str, int] = {}  # канал -> сколько групп ушло (для отчёта)
        # канал -> {"profile": N, "common": N, "universal": N} — чтобы владелец видел,
        # сколько ушло в СВОИ группы категории, сколько в общие, сколько в спецтех-бонус
        # (просьба 04.08: «видно, в скольких профильных и скольких в общих»).
        breakdown: dict[str, dict[str, int]] = {}
        async with get_session() as s:
            per_req = await repo.get_send_target(s, tenant_id)  # групп на заявку (0 = все)
            act_cfg = await repo.get_activity_settings(s, tenant_id)
            # "total" — считать лимит суммарно на заявку, а не на каждый номер
            scope_total = (await repo.get_send_target_scope(s, tenant_id)) == "total"
        # Просьба 06.08: «умный подбор по категориям» — ВСЕГДА включён, без права
        # выключить. Раньше был тумблером (repo.get_smart_routing), теперь жёстко
        # True — рандомный режим (рассылка без учёта типа техники) убран как выбор
        # совсем: заявка на кран без категорий могла улететь в чат экскаваторов.
        smart = True
        # allowed_accs / source_mgr уже вычислены ВЫШЕ (атрибуция ПО АВТОРУ заявки):
        #   None      → во все чаты (broadcast_all или единственный менеджер);
        #   set(...)  → только аккаунты менеджера, ЧЬЯ это заявка.
        target_val = per_req if per_req and per_req > 0 else 1_000_000  # 0 → все подходящие
        # Пороги «живой» группы (сообщений в сутки). Выключено → 0 = приоритета нет.
        thr_profile = act_cfg["active_min_profile"] if act_cfg["enabled"] else 0
        thr_common = act_cfg["active_min_common"] if act_cfg["enabled"] else 0
        # отсев мёртвых чатов (0 = выключено): применяем только когда статистика
        # копится уже несколько дней, иначе выключим свежие группы незаслуженно
        thr_dead = act_cfg.get("dead_max_per_day", 0) if act_cfg["enabled"] else 0
        # Лестница активности: на каждой ступени сначала профильные чаты, потом общие,
        # и только затем ступенька ниже. Мёртвый профильный чат уступает живому общему.
        ladder = act_cfg.get("ladder") or [] if act_cfg["enabled"] else []
        # РАНДОМНЫЙ режим: приоритет по активности не нужен — нужна РОВНАЯ ротация по
        # всем группам (заказчик просит рандом, а не «всегда в самые живые»). Гасим
        # пороги/лестницу, остаётся чистый round-robin по всему пулу.
        if not smart:
            thr_profile = thr_common = thr_dead = 0
            ladder = []

        channels = [
            ("Telegram", Platform.telegram, "telegram", (8, 25)),
            ("MAX", Platform.max, "max", MAX_DELAY),
            ("WhatsApp", Platform.whatsapp, "whatsapp", (8, 25)),
        ]
        # --- Фаза 1: выбор групп ---
        # send_per_request считается ДВУМЯ способами, выбор за владельцем
        # (models.py::send_target_scope):
        #   "per_account" — N чатов на КАЖДЫЙ номер (историческое поведение);
        #   "total"       — N чатов НА ВСЮ ЗАЯВКУ, поровну между номерами.
        # Раньше здесь стоял комментарий «ПОТОЛОК НА ВСЮ ЗАЯВКУ», а код делал
        # ровно обратное — на каждый аккаунт. Из-за этого владелец был уверен,
        # что 20 значит 20, а уходило 134 (7 номеров × ~20). Теперь комментарий
        # и код совпадают, а режим виден и переключается в кабинете.
        # Два прохода: сначала ПРОФИЛЬНЫЕ (совпавшие категории) по всем аккаунтам,
        # потом добор ОБЩИМИ — чтобы профильный чат не вытеснялся общим из-за
        # порядка обработки каналов. `used` копится сквозь всё → одна группа не
        # получает заявку дважды (как Аркона wa1/2/3).
        plans: list[tuple] = []  # (label, worker, group_ids, delay, platform, acc_id)
        # Контекст по каждому каналу считаем ОДИН раз (workers, распределение групп
        # по аккаунтам, активность) и переиспользуем в обоих проходах.
        channel_ctx = []
        touched = False
        for label, platform, key, delay in channels:
            workers = self._tenant_workers_all(self._pool_for(platform), tenant_id)
            # per-manager: рассылаем только аккаунтами этого менеджера
            if allowed_accs is not None:
                workers = [(aid, w) for aid, w in workers if aid in allowed_accs]
            if not workers:
                continue
            all_groups = await self._load_group_refs(tenant_id, platform)
            # per-manager: и только по группам его аккаунтов (NULL-владелец = общие,
            # их отдаём аккаунтам этого же менеджера ниже; чужие аккаунты исключаем)
            if allowed_accs is not None:
                all_groups = [g for g in all_groups
                              if g.account_id is None or g.account_id in allowed_accs]
            # рейтинг активности чатов (из БД, переживает рестарт) — заявка уходит
            # в первую очередь в живые группы
            act_map = {}
            if thr_profile or thr_common:
                async with get_session() as s:
                    act_map = await repo.activity_map(s, tenant_id, platform)
            if not all_groups:
                log.info("tenant %s: %s — 0 групп-получателей (авто-подбор ещё не дал чатов)",
                         tenant_id, label)
                continue
            touched = True
            acc_ids = {aid for aid, _ in workers}
            first_acc = workers[0][0]
            # разложить группы по аккаунту-владельцу; NULL (общие/ручные) → аккаунту,
            # который РЕАЛЬНО состоит в этой группе (иначе отправка падает: чужой
            # аккаунт в чате не сидит). Не определили — на первый, как раньше.
            memberships: dict = {}
            if any(g.account_id is None for g in all_groups):
                for aid, w in workers:
                    try:
                        if hasattr(w, "list_groups"):
                            memberships[aid] = {str(x.get("group_id"))
                                                for x in (await w.list_groups() or [])}
                    except Exception:
                        memberships[aid] = set()
            by_acc: dict[int, list] = {}
            for g in all_groups:
                if g.account_id is None:
                    owner = next((aid for aid in acc_ids
                                  if str(g.group_id) in memberships.get(aid, set())), None)
                    if owner is None:
                        owner = first_acc
                elif g.account_id in acc_ids:
                    owner = g.account_id
                else:
                    continue
                by_acc.setdefault(owner, []).append(g)
            channel_ctx.append((label, platform, key, delay, workers, by_acc, act_map))

        # ЛИМИТ НА КАЖДЫЙ АККАУНТ (мессенджер): send_per_request групп на КАЖДЫЙ
        # привязанный аккаунт. 3 аккаунта × 3 = до 9 сообщений на заявку. `used`
        # дедупит общие группы между аккаунтами (одна группа не получит дважды).
        # is_free (свободная техника) — во все свободные-чаты без лимита.
        # УМНЫЙ режим (smart): два прохода — профильные, потом общие (в пределах
        # лимита аккаунта). РАНДОМНЫЙ (smart=False): один проход по всем группам.
        picked: dict[tuple, dict] = {}   # (label, acc_id) -> {worker, platform, delay, ids}
        per_acc_cap = 10 ** 9 if is_free else target_val
        # РЕЖИМ "total": лимит — не на каждый номер, а НА ВСЮ ЗАЯВКУ, поровну.
        # Считаем номера, у которых реально есть подходящие группы: делить бюджет
        # на пустые аккаунты значит терять их долю впустую.
        total_budget = None
        if not is_free and scope_total and target_val < 1_000_000:
            live_accs = sum(1 for _l, _p, _k, _d, workers, by_acc, _a in channel_ctx
                           for acc_id, _w in workers if by_acc.get(acc_id))
            if live_accs > 0:
                total_budget = target_val
                # Округляем долю ВВЕРХ: при 20 на 7 номеров ровная доля 2 дала бы
                # 14 из 20 — остаток бюджета просто не был бы использован. С долей
                # 3 первые номера берут по 3, а общий счётчик обрежет хвост ровно
                # на 20-м чате.
                per_acc_cap = max(1, -(-target_val // live_accs))
        total_taken = 0
        if is_free:
            passes = [None]
        elif smart:
            passes = ["profile", "common"]
        else:
            passes = ["common"]
        for restrict in passes:
            for label, platform, key, delay, workers, by_acc, act_map in channel_ctx:
                for acc_id, worker in workers:
                    gs = by_acc.get(acc_id, [])
                    if not gs:
                        continue
                    pg = picked.get((label, acc_id))
                    taken = len(pg["ids"]) if pg else 0
                    remaining = per_acc_cap - taken   # сколько ещё можно ЭТОМУ аккаунту
                    if total_budget is not None:
                        # Общий бюджет на заявку: доля номера не важна, если общий
                        # лимит уже выбран — обрезаем ровно по нему.
                        remaining = min(remaining, total_budget - total_taken)
                    if remaining <= 0:
                        continue
                    sel = routing.select_groups(
                        gs, key, matched_ids, target=remaining, exclude_group_ids=used,
                        is_free=is_free, is_chs=is_chs, is_crew_req=is_crew_req,
                        cursors=self._cursors,
                        pool_key=f"{tenant_id}:{key}:{acc_id}", activity=act_map,
                        active_min_profile=thr_profile, active_min_common=thr_common,
                        dead_max_per_day=thr_dead, ladder=ladder,
                        restrict=(restrict or "both"), smart=smart)
                    if not sel:
                        continue
                    used |= {g.group_id for g in sel}   # дедуп общих между аккаунтами/каналами
                    total_taken += len(sel)
                    if pg is None:
                        pg = picked[(label, acc_id)] = {"worker": worker, "platform": platform,
                                                        "delay": delay, "ids": []}
                    pg["ids"] += [g.group_id for g in sel]
                    bd = breakdown.setdefault(label, {"profile": 0, "common": 0, "universal": 0})
                    for g in sel:
                        # Профиль считаем ПЕРВЫМ и по ВСЕМ типам чата: «ТРАЛЫ ШАЛАНДЫ»
                        # при заявке на шаланду — попадание в профиль, а не «универсальный».
                        # Раньше проверка шла по одному category_id, и такие чаты
                        # показывались владельцу в сводке как случайный добор.
                        if g.cat_ids() & matched_ids:
                            bd["profile"] += 1
                        elif g.is_universal:
                            bd["universal"] += 1
                        else:
                            bd["common"] += 1

        for (label, acc_id), pg in picked.items():
            if pg["ids"]:
                plans.append((f"{label}#{acc_id}", pg["worker"], pg["ids"],
                              pg["delay"], pg["platform"], acc_id))
                counts[label] = counts.get(label, 0) + len(pg["ids"])
        if touched:
            self._save_cursors()  # сдвинутые позиции ротации — на диск (переживают рестарт)

        # Помечаем ВЫБРАННЫЕ чаты покрытыми для этой заявки — сразу (оптимистично),
        # чтобы параллельная заявка другого менеджера пошла уже в ДРУГИЕ чаты.
        chosen_chats = [g for p in plans for g in p[2]]
        self._mark_chats_covered(tenant_id, res.clean_text, chosen_chats)
        # СТАТИСТИКА: фиксируем пойманную заявку (для аналитики владельца по менеджерам).
        # Аккаунт пишем АВТОРА заявки (poster_acc), а не слушателя чата — иначе все
        # заявки конторы висели бы на одном аккаунте и отчёт по менеджерам врал.
        planned = sum(len(p[2]) for p in plans)

        # confirm=True: группы посчитаны (breakdown уже готов), но НЕ рассылаем —
        # ждём «✅ Разослать» по кнопке. Статистику (record_request) и саму
        # рассылку откладываем до confirm_plan(), чтобы отменённый предпросмотр
        # не засорял аналитику несостоявшимися заявками.
        if confirm and plans:
            self._plan_seq += 1
            plan_id = str(self._plan_seq)
            self._pending_plans[plan_id] = {
                "tenant_id": tenant_id, "res": res, "plans": plans, "counts": counts,
                "chat_id": chat_id, "message_id": message_id, "notify": notify,
                "source_mgr": source_mgr, "poster_acc": poster_acc,
                "source_account_id": source_account_id, "planned": planned,
                # breakdown нужен ПОСЛЕ подтверждения: отчёт «Заявка принята»
                # обещает разбивку «проф. / общ.», а confirm_plan его не возвращал,
                # и человек не видел её никогда.
                "breakdown": breakdown,
                "ts": time.time(),
            }
            return {"ok": True, "planned": planned, "counts": dict(counts),
                    "breakdown": breakdown, "plan_id": plan_id,
                    "awaiting_confirm": True, "reason": "",
                    # kind/matched_names — просьба 04.08: превью должно называть
                    # категорию («Самосвал»), не просто «профильных N», и явно
                    # подписывать «Машинист»/«Свободная техника»/«ЧС» отдельно от
                    # обычной заявки, а не смешивать всё в «профильных/общих».
                    "kind": res.kind, "matched_names": [c.name for c in res.matched],
                    # common/common_applied — просьба 04.08: превью должно явно
                    # сказать, сработал ли #общий (мимо своих чатов — по всей
                    # команде), или тег был проигнорирован (нет прав у менеджера).
                    "common": res.common, "common_applied": common_applied}

        # СТАТИСТИКА: фиксируем пойманную заявку (для аналитики владельца по менеджерам).
        # Аккаунт пишем АВТОРА заявки (poster_acc), а не слушателя чата — иначе все
        # заявки конторы висели бы на одном аккаунте и отчёт по менеджерам врал.
        try:
            async with get_session() as s:
                await repo.record_request(
                    s, tenant_id, source_mgr, (poster_acc or source_account_id),
                    chat_id, message_id,
                    res.kind, ", ".join(c.name for c in res.matched), planned)
        except Exception as e:
            log.warning("tenant %s: не удалось записать статистику заявки: %s", tenant_id, e)

        # --- Фаза 2: рассылка по ВСЕМ каналам ПАРАЛЛЕЛЬНО и НЕблокирующе (как Аркона:
        #     MAX не ждёт TG/WA, а слушатель не залипает на время рассылки). ---
        if plans:
            dispatch_id = self._spawn_dispatch(tenant_id, res, plans, counts,
                                               chat_id, message_id, notify, planned)
            return {"ok": True, "planned": planned, "counts": dict(counts),
                    "breakdown": breakdown, "dispatch_id": dispatch_id, "reason": ""}
        # некуда слать вообще — всё равно шлём отчёт (0 групп), чтобы было видно
        if not notify:
            self._spawn(self._send_report(tenant_id, res, counts))
        # ПОЧЕМУ 0: при рассылке «от лица автора» частая причина — аккаунт автора
        # не в сети (сессия отвалилась) или у него ещё нет групп. Без этой строки
        # человек видит «0 групп» и не понимает, что чинить.
        reason = "no_groups"
        if allowed_accs is not None:
            live = [a for a in allowed_accs
                    if a in self._tg_workers or a in self._max_workers
                    or a in self._wa_workers]
            if not live:
                reason = "offline"
                why = ("⚠️ Заявка принята, но рассылать НЕКОМУ: ваш аккаунт сейчас не в сети.\n"
                       "Переподключите его — «📱 Подключить аккаунт»." if notify else
                       "⚠️ Заявка поймана, но рассылать НЕКОМУ: аккаунт менеджера сейчас "
                       "не в сети — переподключите его в кабинете («📱 Подключить аккаунт»).")
            else:
                why = ("⚠️ Заявка принята, но подходящих чатов не нашлось.\n"
                       "Откройте «🏷 Группы и категории» → «🔍 Проверить и поправить "
                       "получателей» — бот подберёт чаты сам." if notify else
                       "⚠️ Заявка поймана, но у аккаунта менеджера нет подходящих групп. "
                       "Проверьте «🏷 Группы и категории» — там можно подобрать чаты.")
            if notify:
                await notify(why)
            else:
                self._spawn(self._send_plain_report(tenant_id, why))
        elif notify:
            await notify("⚠️ Заявка принята, но подходящих чатов не нашлось.\n"
                         "Откройте «🏷 Группы и категории» → «🔍 Проверить и поправить "
                         "получателей» — бот подберёт чаты сам.")
        return {"ok": False, "planned": 0, "counts": {}, "reason": reason}

    def _spawn_dispatch(self, tenant_id: int, res, plans: list[tuple], counts: dict,
                        chat_id: int, message_id: int, notify, planned: int) -> str:
        """Общий хвост handle_request/confirm_plan: завести dispatch_id, инициализировать
        прогресс, запустить фоновую рассылку. Вынесено отдельно, чтобы «сразу»
        (confirm=False) и «после подтверждения» (confirm_plan) не расходились кодом."""
        self._dispatch_seq += 1
        dispatch_id = str(self._dispatch_seq)
        self._dispatch_progress[dispatch_id] = {
            "total": planned, "delivered": 0,
            "by_ch": {ch: [0, n] for ch, n in counts.items()},
            "sent": {},   # label -> {"worker", "refs"} — для удаления при отмене
        }
        task = self._spawn(self._dispatch(tenant_id, res, plans, counts,
                                          chat_id, message_id, notify=notify,
                                          dispatch_id=dispatch_id))
        self._active_dispatches[dispatch_id] = (tenant_id, task)
        return dispatch_id

    def _purge_stale_plans(self) -> None:
        now = time.time()
        stale = [pid for pid, p in self._pending_plans.items()
                if now - p["ts"] > PLAN_TTL_SEC]
        for pid in stale:
            self._pending_plans.pop(pid, None)

    async def confirm_plan(self, plan_id: str, tenant_id: int | None = None) -> dict | None:
        """Владелец нажал «✅ Разослать» на предпросмотре (просьба 04.08). Забирает
        сохранённый план, дописывает статистику и ЗАПУСКАЕТ реальную рассылку —
        то же самое, что handle_request(confirm=False) делал бы сразу. Возвращает
        {ok, planned, counts, breakdown, dispatch_id} либо None (план не найден,
        протух или чужой tenant_id — угадать чужой plan_id кнопкой нельзя)."""
        self._purge_stale_plans()
        p = self._pending_plans.pop(plan_id, None)
        if not p:
            # Различаем «уже подтверждён» и «протух/не найден». Раньше оба случая
            # давали None, и бот отвечал «Предпросмотр устарел, пришлите заявку
            # заново» даже на ВТОРОЙ тап по «Разослать» — рассылка при этом уже
            # шла, человек верил сообщению и отправлял дубль партнёрам.
            if plan_id in self._confirmed_plans:
                return {"already": True}
            return None
        self._confirmed_plans[plan_id] = time.time()
        if len(self._confirmed_plans) > 500:      # не копим бесконечно
            cut = time.time() - PLAN_TTL_SEC * 4
            self._confirmed_plans = {k: v for k, v in self._confirmed_plans.items() if v >= cut}
        if tenant_id is not None and p["tenant_id"] != tenant_id:
            self._pending_plans[plan_id] = p   # чужой запрос — вернуть план на место
            return None
        try:
            async with get_session() as s:
                await repo.record_request(
                    s, p["tenant_id"], p["source_mgr"],
                    (p["poster_acc"] or p["source_account_id"]),
                    p["chat_id"], p["message_id"], p["res"].kind,
                    ", ".join(c.name for c in p["res"].matched), p["planned"])
        except Exception as e:
            log.warning("tenant %s: не удалось записать статистику заявки: %s", p["tenant_id"], e)
        dispatch_id = self._spawn_dispatch(
            p["tenant_id"], p["res"], p["plans"], p["counts"],
            p["chat_id"], p["message_id"], p["notify"], p["planned"])
        return {"ok": True, "planned": p["planned"], "counts": dict(p["counts"]),
                "breakdown": p.get("breakdown") or {}, "dispatch_id": dispatch_id}

    def discard_plan(self, plan_id: str, tenant_id: int | None = None) -> bool:
        """Владелец нажал «❌ Отмена» на предпросмотре — план выбрасывается,
        рассылки не было вообще (в отличие от cancel_dispatch — там она уже шла).

        ВАЖНО: возвращаем чаты «в оборот». При построении плана они помечаются
        покрытыми оптимистично, и без отката отменённая заявка на 6 часов
        выжигала охват: повторная отправка того же текста уходила в заметно
        меньшее число чатов, вплоть до нуля, и человек не понимал, почему.
        """
        p = self._pending_plans.get(plan_id)
        if not p or (tenant_id is not None and p["tenant_id"] != tenant_id):
            return False
        self._pending_plans.pop(plan_id, None)
        try:
            chats = [g for pl in p.get("plans", []) for g in pl[2]]
            self._unmark_chats_covered(p["tenant_id"], p["res"].clean_text, chats)
        except Exception as e:
            log.warning("откат покрытия чатов при отмене плана %s: %s", plan_id, e)
        # Курсоры ротации назад не крутим СОЗНАТЕЛЬНО: они общие на контору и за
        # время предпросмотра их могла сдвинуть заявка другого менеджера — откат
        # затёр бы чужую позицию. Цена ошибки разная: съехавший курсор means
        # «следующая заявка начнёт с другого места по кругу» (охват не теряется),
        # а невозвращённое покрытие режет охват прямо сейчас.
        return True

    def cancel_dispatch(self, dispatch_id: str, tenant_id: int | None = None) -> bool:
        """Отменить рассылку по кнопке. True — реально остановили ещё не завершённую
        задачу. tenant_id (если передан) сверяется — чтобы кнопкой из чужого отчёта
        нельзя было погасить рассылку другого тенанта по угаданному dispatch_id."""
        entry = self._active_dispatches.get(dispatch_id)
        if not entry:
            return False
        owner_tenant, task = entry
        if tenant_id is not None and owner_tenant != tenant_id:
            return False
        if task.done():
            return False
        # ПОМЕТИТЬ ДО cancel(): только здесь известно, что отмену запросил человек.
        # В самой задаче отмена по кнопке и отмена при остановке движка выглядят
        # одинаково, а решают разное — отзывать доставленное или не трогать его.
        self._owner_cancelled.add(dispatch_id)
        task.cancel()
        return True

    def _bump_progress(self, dispatch_id: str | None, label: str, ok: int,
                       worker=None, sent_refs: list[dict] | None = None) -> None:
        """Учесть реально отправленную пачку в self._dispatch_progress — по ходу
        рассылки, а не только в конце. Без этого отмена кнопкой в середине
        рассылки честно сказала бы «0 из N» вместо «сколько успели».

        worker/sent_refs — для кнопки «Отменить и удалить» (просьба 04.08):
        накапливаем refs (WAMessageKey / TG msg.id / MAX msg.id) КАЖДОГО реально
        отправленного сообщения этого dispatch, сгруппированные по воркеру-каналу,
        чтобы при отмене можно было вызвать worker.delete_sent(refs)."""
        if not dispatch_id:
            return
        p = self._dispatch_progress.get(dispatch_id)
        if not p:
            return
        if ok > 0:
            p["delivered"] += ok
            entry = p["by_ch"].setdefault(label.split("#")[0], [0, 0])
            entry[0] += ok
        if worker is not None and sent_refs:
            sw = p.setdefault("sent", {}).setdefault(label, {"worker": worker, "refs": []})
            sw["refs"].extend(sent_refs)

    async def _dispatch(self, tenant_id: int, res, plans: list[tuple], counts: dict,
                        chat_id: int = 0, message_id: int = 0, notify=None,
                        dispatch_id: str | None = None):
        """Параллельная рассылка по каналам (фоновая задача). Анти-бан пейсинг:
        после каждых batch_size отправленных групп — пауза pause_min минут (0 = без пауз).
        Отчёт уходит СРАЗУ (клиент видит «принято»), рассылка идёт следом.

        notify — если заявку прислали БОТУ в личку, отчёты уходят автору в бот
        (вместо отдельного чата отчётов).

        dispatch_id — ключ в self._dispatch_progress/self._active_dispatches: по нему
        владелец может отменить рассылку кнопкой (cancel_dispatch), а этот метод по
        ходу отправки обновляет прогресс, чтобы честно сказать «X из Y», а не «0»."""
        # ВСЁ тело метода — под одним cancel-перехватом: кнопка «Отменить» может
        # прервать рассылку в ЛЮБОЙ точке, включая пролог (чтение настроек) и
        # начальный отчёт, не только сам gather ниже. Без этого сверхбыстрая
        # отмена (доля секунды после нажатия «Разослать») роняла бы задачу
        # необработанным CancelledError мимо финального try/except, и владелец
        # не получил бы вообще никакого сообщения об отмене.
        try:
            await self._dispatch_body(tenant_id, res, plans, counts, chat_id,
                                      message_id, notify, dispatch_id)
        except asyncio.CancelledError:
            by_owner = bool(dispatch_id) and dispatch_id in self._owner_cancelled
            await self._report_cancelled(tenant_id, notify, dispatch_id,
                                         by_owner=by_owner)
        finally:
            if dispatch_id:
                self._active_dispatches.pop(dispatch_id, None)
                self._dispatch_progress.pop(dispatch_id, None)
                self._owner_cancelled.discard(dispatch_id)

    async def _report_cancelled(self, tenant_id: int, notify, dispatch_id: str | None,
                                by_owner: bool = True) -> None:
        """Рассылка прервана. ДВА РАЗНЫХ СОБЫТИЯ, и путать их нельзя:

        by_owner=True — владелец нажал «🛑 Отменить рассылку». Просьба 04.08: то,
        что успело уйти, не просто фиксируем в отчёте, а ПЫТАЕМСЯ отозвать «для
        всех» — по каждому каналу своим API. WhatsApp/Telegram могут отклонить
        отзыв, если истекло окно ревокации: не ошибка, честно показываем.

        by_owner=False — рассылку оборвала ОСТАНОВКА ДВИЖКА (деплой, перезапуск
        супервизором, выключение ПК). Здесь удалять доставленное НЕЛЬЗЯ: человек
        ничего не отменял, заявка настоящая, партнёры её уже читают. 13.08 деплой
        в 15:22 прошёл по ветке «отменили» и стёр заявку из 12 telegram-групп —
        клиент пришёл спрашивать, кто отменял. Ничего не трогаем, говорим правду
        и подсказываем, что делать: повтор заявки уходит ТОЛЬКО в чаты, которые её
        не получили (чат-уровневый дедуп, CHAT_DUP_WINDOW), так что дублей у тех,
        кто уже получил, не будет."""
        prog = self._dispatch_progress.get(dispatch_id) if dispatch_id else None
        if prog and not by_owner:
            left = max(0, int(prog["total"]) - int(prog["delivered"]))
            lines = [f"⚠️ Рассылка прервана перезапуском сервиса — успели отправить "
                     f"{prog['delivered']} из {prog['total']} групп"]
            for ch, (ok, tot) in sorted(prog["by_ch"].items()):
                lines.append(f"  {ch}: {ok} из {tot}")
            lines.append("\n✅ Отправленное осталось на месте — ничего не удаляли.")
            if left:
                lines.append(f"Оставшиеся {left} групп заявку НЕ получили. "
                             f"Пришлите её ещё раз — повтор уйдёт только в те чаты, "
                             f"где её не было.")
            cancel_text = "\n".join(lines)
        elif prog:
            lines = [f"⛔ Рассылку отменили — успели отправить "
                     f"{prog['delivered']} из {prog['total']} групп"]
            for ch, (ok, tot) in sorted(prog["by_ch"].items()):
                lines.append(f"  {ch}: {ok} из {tot}")
            del_deleted = del_failed = 0
            for label, sw in (prog.get("sent") or {}).items():
                worker, refs = sw.get("worker"), sw.get("refs") or []
                if not refs or not hasattr(worker, "delete_sent"):
                    continue
                try:
                    dres = await worker.delete_sent(refs)
                except Exception as e:
                    log.warning("tenant %s: %s — удаление отправленного упало: %s",
                               tenant_id, label, e)
                    dres = {"deleted": 0, "failed": len(refs)}
                del_deleted += dres.get("deleted", 0)
                del_failed += dres.get("failed", 0)
            if del_deleted or del_failed:
                lines.append(f"\n🗑 Удаление уже отправленного: удалено {del_deleted}"
                             + (f", не удалось {del_failed} (истекло окно отзыва — "
                                "у получателя сообщение осталось)" if del_failed else ""))
            elif prog["delivered"] > 0:
                lines.append("\n🗑 Удалить отправленное не удалось (нет данных для отзыва).")
            cancel_text = "\n".join(lines)
        elif by_owner:
            cancel_text = "⛔ Рассылка отменена."
        else:
            cancel_text = ("⚠️ Рассылка прервана перезапуском сервиса. "
                           "Пришлите заявку ещё раз.")
        try:
            if notify:
                await notify(cancel_text)
            else:
                await self._send_plain_report(tenant_id, cancel_text)
        except Exception as e:
            log.warning("tenant %s: не отправил отчёт об отмене: %s", tenant_id, e)
        log.info("tenant %s: рассылка (dispatch_id=%s) %s", tenant_id, dispatch_id,
                 "отменена вручную" if by_owner else "оборвана остановкой движка")

    async def _dispatch_body(self, tenant_id: int, res, plans: list[tuple], counts: dict,
                             chat_id: int, message_id: int, notify, dispatch_id: str | None):
        """Тело _dispatch, вынесенное отдельно ради ЕДИНОЙ точки перехвата отмены
        в самом _dispatch (см. его docstring)."""
        # Пролог НЕ должен ронять рассылку: раньше сбой БД при чтении настроек или
        # ошибка отправки отчёта выбрасывали исключение ДО отправки — заявка
        # терялась целиком, хотя группы уже были выбраны.
        batch_size, pause_sec = 0, 0
        bcast_text = res.clean_text
        try:
            from app.tenant import runner as _runner
            bot_at = f"@{_runner.MAIN_BOT_USERNAME}" if _runner.MAIN_BOT_USERNAME else ""
            async with get_session() as s:
                batch_size, pause_sec = await repo.get_send_pacing(s, tenant_id)
                # РЕКЛАМНАЯ ПОДПИСЬ под текстом заявки в чужих чатах спецтехники
                # (в отчёт владельцу НЕ идёт — там остаётся res.clean_text).
                # Кому её добавлять, решает repo.promo_footer_for: платящие и
                # освобождённые конторы рассылают без подписи.
                footer = await repo.promo_footer_for(s, tenant_id, bot_at)
            if footer:
                bcast_text = f"{res.clean_text}\n\n{footer}"
        except Exception as e:
            log.warning("tenant %s: настройки пейсинга/рекламы недоступны (%s) — шлю без пауз",
                        tenant_id, e)
        try:
            # отчёт до долгой рассылки. Если заявку прислали в бот, автор уже увидел
            # ответ «принято, ушло в N чатов» — второй раз то же самое не пишем.
            if not notify:
                await self._send_report(tenant_id, res, counts)
        except Exception as e:
            log.warning("tenant %s: стартовый отчёт не ушёл (%s) — рассылку продолжаю",
                        tenant_id, e)

        async def _run(label, worker, gids, delay, platform, acc_id):
            failed: list[str] = []
            delivered = 0            # сколько РЕАЛЬНО подтвердил адаптер
            account_error = ""       # отказ уровня аккаунта/воркера (не группы)
            # Один аккаунт — одна рассылка за раз: параллельные заявки иначе шлют
            # наперегонки и обнуляют смысл пауз анти-бана.
            lock = self._acc_locks.setdefault(acc_id, asyncio.Lock())
            await lock.acquire()
            try:
                if batch_size and batch_size > 0 and len(gids) > batch_size:
                    ok = err = 0
                    # ВНУТРИ ПАЧКИ ШЛЁМ БЫСТРО. Пачка имитирует ручную пересылку:
                    # человек выделяет 5 чатов и отправляет их одним движением, а
                    # отдыхает МЕЖДУ пачками. Раньше здесь стояла обычная задержка
                    # 8-25с между каждым сообщением, и она складывалась с паузой
                    # между пачками — на 200 групп выходил час вместо ожидаемых 25
                    # минут, а сама настройка «пачка + пауза» теряла смысл.
                    for i in range(0, len(gids), batch_size):
                        chunk = gids[i:i + batch_size]
                        # Профиль темпа — СВОЙ на каждую пачку, не один и тот же
                        # (1, 3) весь прогон: в этой пачке может быть условно 3-6с
                        # между сообщениями, в следующей — 1-3с, потом 4-7с. Ритм
                        # не должен быть константой — это и есть тот самый сигнал
                        # «идентичные интервалы», который легко фингерпринтится.
                        in_batch = (random.choice(IN_BATCH_PROFILES)
                                   if pause_sec > 0 else delay)
                        # Вариация — ПО ПАЧКЕ, не по всей заявке разом и не по
                        # каждой группе: пачка = одно движение диспетчера, и
                        # текст внутри нее логично одинаковый (как при ручной
                        # пересылке одним жестом в несколько чатов), а между
                        # пачками — как будто человек перепечатал чуть иначе.
                        chunk_text = (_vary_broadcast_text(bcast_text)
                                     if random.random() < TEXT_VARY_PROB else bcast_text)
                        stat = await worker.broadcast(chunk_text, chunk, delay=in_batch)
                        batch_ok = stat.get("ok", 0)
                        ok += batch_ok; err += stat.get("error", 0)
                        failed += list(stat.get("failed") or [])
                        account_error = account_error or str(stat.get("account_error") or "")
                        self._bump_progress(dispatch_id, label, batch_ok,
                                           worker=worker, sent_refs=stat.get("sent_refs"))
                        if pause_sec > 0 and i + batch_size < len(gids):
                            # Джиттер ±25%: ждать секунда-в-секунду одно и то же
                            # число каждый раз — само по себе роботный паттерн.
                            jittered = pause_sec * random.uniform(
                                1 - PAUSE_JITTER, 1 + PAUSE_JITTER)
                            log.info("tenant %s: %s — пауза %.0fс после %d групп (анти-бан)",
                                     tenant_id, label, jittered, i + len(chunk))
                            await asyncio.sleep(jittered)
                    delivered = ok
                    log.info("tenant %s: %s ok=%s err=%s total=%s (пачками по %s)",
                             tenant_id, label, ok, err, len(gids), batch_size)
                else:
                    stat = await worker.broadcast(bcast_text, gids, delay=delay)
                    failed = list(stat.get("failed") or [])
                    delivered = int(stat.get("ok") or 0)
                    account_error = str(stat.get("account_error") or "")
                    self._bump_progress(dispatch_id, label, delivered,
                                       worker=worker, sent_refs=stat.get("sent_refs"))
                    # Запоминаем, ЧТО и КУДА ушло — чтобы поймать ответы людей.
                    # Пока отслеживание выключено, в БД ничего не пишется.
                    try:
                        refs = stat.get("sent_refs") or []
                        if refs:
                            async with get_session() as _s:
                                if await repo.get_track_replies(_s):
                                    await repo.remember_sent(
                                        _s, tenant_id, platform, refs,
                                        request_msg_id=str(message_id))
                    except Exception as _e:
                        log.debug("не запомнил отправленные сообщения: %s", _e)
                    log.info("tenant %s: %s ok=%s err=%s total=%s", tenant_id, label,
                             stat.get("ok"), stat.get("error"), stat.get("total"))
            except Exception as e:
                log.warning("tenant %s: %s рассылка упала: %s", tenant_id, label, e)
            finally:
                lock.release()
            # ЧЕСТНЫЙ УЧЁТ: недоставленным считаем всё, что адаптер не подтвердил.
            # Раньше считали «всё, кроме failed», а при отказе аккаунта (воркер
            # WhatsApp лежит, FloodWait/бан в Telegram) адаптеры оставляют failed
            # пустым — клиент получал «📬 Доставлено: 22 из 22», хотя не ушло ничего.
            undelivered = max(0, len(gids) - delivered)
            stalled = undelivered - len(failed)   # группы, до которых даже не дошли
            if account_error or stalled > 0:
                log.warning("tenant %s: %s — рассылку оборвал сбой аккаунта (%s); "
                            "не получили заявку %d групп",
                            tenant_id, label, account_error or "воркер не подтвердил отправку",
                            undelivered)
            # Здоровье получателей: подряд падающие группы отключаем, чтобы не
            # долбиться в мёртвый чат (закрыт топик, кик, нет прав) на каждой заявке.
            # При отказе аккаунта успехом не помечаем НИКОГО: иначе накопленные
            # fail_streak мёртвых чатов обнулялись бы, и они не отключались бы никогда.
            try:
                sent_ok = set() if (account_error or stalled > 0) else (set(gids) - set(failed))
                async with get_session() as s:
                    disabled = await repo.mark_send_results(
                        s, tenant_id, platform, set(failed), sent_ok,
                        account_id=acc_id)
                if disabled:
                    log.warning("tenant %s: отключены мёртвые группы: %s", tenant_id, disabled)
                    # названия групп приходят из мессенджера — экранируем, иначе «<»
                    # ломает HTML-разметку отчёта и сообщение вообще не уходит
                    names = "\n".join(f"  • {t}" for t in disabled)
                    self._spawn(self._send_plain_report(
                        tenant_id,
                        "🚫 Отключены недоступные группы (5 неудач подряд):\n"
                        f"{names}\n\n"
                        "Вернуть: «Группы и категории» → «🔍 Проверить и поправить»."))
            except Exception as e:
                    log.warning("tenant %s: не удалось учесть результаты отправки: %s", tenant_id, e)
            return (label, len(gids), undelivered, bool(account_error or stalled > 0))

        # РАЗНОС СТАРТА НОМЕРОВ (просьба 17.08). Раньше gather поднимал все планы
        # разом: при теге #общий семь сессий одной конторы с ОДНОГО IP начинали
        # слать в одну и ту же секунду. Живой человек не рассылает с семи
        # телефонов синхронно, а для антифрода это заметный признак фермы —
        # причём именно сетевой, который никаким пейсингом внутри пачки не
        # маскируется. Первый номер стартует сразу, каждый следующий — с
        # небольшой случайной задержкой.
        async def _run_staggered(idx: int, plan):
            if idx:
                await asyncio.sleep(random.uniform(*ACCOUNT_STAGGER))
            return await _run(*plan)

        results = await asyncio.gather(
            *[_run_staggered(i, p) for i, p in enumerate(plans)],
            return_exceptions=True)

        # ВТОРОЙ ОТЧЁТ — ПО ФАКТУ (как в Арконе: сначала «поставлена в рассылку»,
        # потом реальная доставка). Первый отчёт уходит сразу и говорит, сколько
        # групп ВЗЯТО В РАБОТУ; этот — сколько реально дошло.
        try:
            by_ch: dict = {}
            broken: set[str] = set()     # каналы, где рассылку оборвал сбой аккаунта
            for r in results:
                if not isinstance(r, tuple) or len(r) < 3:
                    continue
                label, total_g, bad_g = r[0], r[1], r[2]
                ch = label.split("#")[0]
                if len(r) > 3 and r[3]:
                    broken.add(ch)
                t_all, t_bad = by_ch.get(ch, (0, 0))
                by_ch[ch] = (t_all + total_g, t_bad + bad_g)
            if by_ch:
                total = sum(v[0] for v in by_ch.values())
                bad = sum(v[1] for v in by_ch.values())
                # СТАТИСТИКА: реальный охват (доставлено групп) — в аналитику.
                try:
                    async with get_session() as s:
                        await repo.set_request_delivered(s, tenant_id, chat_id,
                                                         message_id, total - bad)
                except Exception:
                    pass
                lines = [f"📬 Доставлено: {total - bad} из {total} групп"]
                for ch, (t_all, t_bad) in sorted(by_ch.items()):
                    lines.append(f"  {ch}: {t_all - t_bad} из {t_all}"
                                 + (f" (не дошло {t_bad})" if t_bad else ""))
                if broken:
                    # Человек должен понять, что делать: молчаливое «не дошло»
                    # выглядит как мелкий сбой, а на деле канал стоит целиком.
                    lines.append(
                        f"\n⚠️ {', '.join(sorted(broken))}: рассылку оборвал сбой аккаунта "
                        f"(нет связи, лимит или разлогин). Эти группы заявку НЕ получили.\n"
                        f"Проверьте «📊 Статус» и при необходимости пришлите заявку заново.")
                    # Снимаем дедуп: без этого повтор той же заявки в течение 5 минут
                    # получал бы «⚠️ Повторная заявка — не рассылаю», и клиент был
                    # заперт в ситуации «до партнёров не дошло, а перезакинуть нельзя».
                    self._forget_dedup(tenant_id, message_id, res.clean_text,
                                       source_chat_id=chat_id)
                names = ", ".join(c.name for c in res.matched) or "без типа"
                lines.append(f"\nЗаявка [{names}]: {(res.clean_text or '')[:70]}…")
                # Заявку прислали в бот → факт доставки уходит АВТОРУ туда же.
                if notify:
                    await notify("\n".join(lines))
                else:
                    await self._send_plain_report(tenant_id, "\n".join(lines))
        except Exception as e:
            log.warning("tenant %s: итоговый отчёт не отправлен: %s", tenant_id, e)

    async def _notify_duplicate(self, tenant_id: int, res):
        """Повторная заявка (< 5 мин) — сообщить в чат-отчётов, что НЕ рассылаем (как Аркона)."""
        async with get_session() as s:
            rc = await repo.get_report_chat(s, tenant_id)
        if not rc:
            return
        worker = self._tenant_worker(self._pool_for(rc.platform), tenant_id)
        if not worker:
            return
        msg = ("⚠️ Повторная заявка — уже рассылалась менее 5 минут назад, "
               "повторно НЕ рассылаю.\n\n— — — текст — — —\n" + _html((res.clean_text or "")[:600]))
        try:
            await worker.broadcast(msg, [rc.chat_id], delay=(0, 0))
        except Exception as e:
            log.warning("tenant %s: не отправил уведомление о повторной заявке: %s", tenant_id, e)

    def register_dm(self, tenant_id: int, sender) -> None:
        """Клиентский бот регистрирует способ написать человеку В БОТ:
        sender(tg_id: int, text: str). Через него уходят отчёты и предупреждения —
        отдельный «чат отчётов» в этом продукте не нужен."""
        self._dm_senders[int(tenant_id)] = sender

    def unregister_dm(self, tenant_id: int) -> None:
        self._dm_senders.pop(int(tenant_id), None)

    def set_uni_sender(self, sender) -> None:
        """ЗАПАСНОЙ канал: единый бот, обслуживающий ВСЕ конторы сразу.

        register_dm вызывается только из runner.start_tenant_bot, то есть
        конторой со СВОИМ ботом. У конторы, живущей в едином боте, своего бота
        нет — она бы никогда не попала в _dm_senders, и все сообщения движка
        (отчёты о доставке, «аккаунт отвалился», «подписка кончилась») молча
        исчезали бы: _dm возвращает False без единой записи в лог.

        Регистрируется один раз при старте единого бота. Персональный sender
        конторы приоритетнее — легаси-кабинеты продолжают писать сами собой.
        """
        self._uni_sender = sender

    async def _dm(self, tenant_id: int, tg_id, text: str) -> bool:
        """Написать человеку в бот. True — доставлено."""
        sender = self._dm_senders.get(int(tenant_id)) or self._uni_sender
        if not sender or not tg_id:
            return False
        try:
            await sender(int(tg_id), text)
            return True
        except Exception as e:
            log.warning("tenant %s: не смог написать в бот пользователю %s: %s",
                        tenant_id, tg_id, e)
            return False

    async def _dm_owner(self, tenant_id: int, text: str) -> bool:
        """Написать ВЛАДЕЛЬЦУ конторы в бот (общие предупреждения движка)."""
        try:
            async with get_session() as s:
                t = await repo.get_tenant(s, tenant_id)
            return await self._dm(tenant_id, t.owner_tg_id if t else None, text)
        except Exception:
            return False

    async def _dm_service_owner(self, text: str) -> bool:
        """Написать ВЛАДЕЛЬЦУ СЕРВИСА в ГЛАВНОГО бота.

        Отличать от _dm_owner: тот пишет КЛИЕНТУ в его кабинет. Сюда уходит
        телеметрия самого сервиса (сбор контактов, состояние движка) — клиенту
        она не принадлежит и в его кабинете читается как спам: 13.08 владелец
        увидел на скриншоте клиента «👥 Собрал новые контакты» и «📊 Ежедневный
        рейтинг групп» и попросил убрать.

        Адресат и способ доставки — те же, что у суточного дайджеста контактов
        (см. send_lead_digest): первый из ADMIN_TG_IDS, через get_main_bot().

        ТЕКСТ — HTML: у главного бота parse_mode="HTML" по умолчанию (registrar/
        bot.py при создании Bot). Всё, что пришло от людей — названия контор,
        имена, тексты заявок, — прогоняй через _html(), иначе одиночный «<»
        заставит Telegram отклонить сообщение и отчёт молча исчезнет.

        В КАБИНЕТ НЕ ПАДАЕМ НИКОГДА: там сидит клиент, а это не его сводка. Если
        главный бот не поднят — отчёт теряется, и это осознанно (так же в
        send_lead_digest). Одиночный режим (ADMIN_TG_IDS пуст) сюда не заходит
        вовсе: там владелец конторы сам себе владелец сервиса, и вызывающий
        обязан написать ему в кабинет напрямую — см. ветку solo в
        daily_lead_harvest.
        """
        admins = sorted(config.ADMIN_TG_IDS)
        if not admins:
            log.warning("отчёт владельцу сервиса не ушёл: ADMIN_TG_IDS пуст")
            return False
        try:
            from app.registrar.bot import get_main_bot
            main_bot = get_main_bot()
            if main_bot is None:
                # Ловушка настройки: ADMIN_TG_IDS задан, а REGISTRAR_BOT_TOKEN пуст —
                # run.py тогда не зовёт set_main_bot, и писать владельцу некуда.
                log.warning("отчёт владельцу сервиса не ушёл: главный бот не поднят "
                            "(REGISTRAR_BOT_TOKEN пуст?)")
                return False
            await main_bot.send_message(admins[0], text)
            return True
        except Exception as e:
            log.warning("отчёт владельцу сервиса не ушёл: %s", e)
            return False

    async def _send_report(self, tenant_id: int, res, counts: dict):
        """Отправить сводку о рассылке в чат-отчётов тенанта (если задан)."""
        async with get_session() as s:
            rc = await repo.get_report_chat(s, tenant_id)
        if not rc:
            return
        names = ", ".join(c.name for c in res.matched) or "без типа → общие"
        total = sum(counts.values())
        # ОТЧЁТ — ПРОСТОЙ ТЕКСТ, без HTML: он уходит в MAX/WhatsApp/Telegram-аккаунт,
        # а они разметку не парсят — клиент видел литеральные «<b>».
        # Формулировка честная: на этот момент рассылка только НАЧИНАЕТСЯ (как «поставлена
        # в рассылку» у Арконы); факт доставки придёт вторым сообщением.
        lines = [f"✅ {res.kind} [{names}] поставлена в рассылку — {total} групп"]
        for ch in ("MAX", "WhatsApp", "Telegram"):
            lines.append(f"  {ch}: {counts.get(ch, 0)} групп" if ch in counts else f"  {ch}: —")
        if res.contact:
            lines.append(f"  ☎️ {res.contact}")
        report = "\n".join(lines) + f"\n\n— — — текст — — —\n{res.clean_text}"
        worker = self._tenant_worker({
            Platform.max: self._max_workers,
            Platform.whatsapp: self._wa_workers,
            Platform.telegram: self._tg_workers,
        }[rc.platform], tenant_id)
        if worker:
            try:
                await worker.broadcast(report, [rc.chat_id], delay=(0, 0))
            except Exception as e:
                log.warning("tenant %s: не отправил отчёт: %s", tenant_id, e)

    def _tenant_worker(self, pool: dict, tenant_id: int):
        for aid, w in pool.items():
            if self._acc_tenant.get(aid) == tenant_id and getattr(w, "started", getattr(w, "_started", False)):
                return w
        return None

    def _tenant_workers_all(self, pool: dict, tenant_id: int) -> list[tuple]:
        """ВСЕ живые воркеры тенанта в пуле → [(account_id, worker)] (для мультиаккаунта:
        у каждого аккаунта свои группы, дедуп общих между аккаунтами)."""
        out = []
        for aid, w in pool.items():
            if self._acc_tenant.get(aid) == tenant_id and getattr(w, "started", getattr(w, "_started", False)):
                out.append((aid, w))
        return out

    def _pool_for(self, platform: Platform) -> dict:
        return {Platform.telegram: self._tg_workers,
                Platform.max: self._max_workers,
                Platform.whatsapp: self._wa_workers}[platform]

    async def create_source_group(self, tenant_id: int, platform: Platform) -> dict | None:
        """Создать группу-источник в мессенджере через активный аккаунт тенанта,
        назвать «{компания} · незакрытые заявки», записать как источник и поднять
        слушатель. Возвращает {chat_id, invite, title} либо None."""
        async with get_session() as s:
            t = await repo.get_tenant(s, tenant_id)
        company = (t.company_name if t else "") or "Компания"
        title = f"{company} · незакрытые заявки"

        pool = {
            Platform.telegram: self._tg_workers,
            Platform.max: self._max_workers,
            Platform.whatsapp: self._wa_workers,
        }[platform]
        worker = self._tenant_worker(pool, tenant_id)
        if not worker or not hasattr(worker, "create_group"):
            return None
        res = await worker.create_group(title)
        if not res or not res.get("chat_id"):
            return None
        chat_id = str(res["chat_id"])
        invite = res.get("invite", "") or ""
        # найти аккаунт-источник этой платформы и пометить is_source
        async with get_session() as s:
            accounts = await repo.list_accounts(s, tenant_id, platform)
            for a in accounts:
                if a.status == AccountStatus.active:
                    a.is_source = True
            await repo.set_source(s, tenant_id, platform, chat_id, title, invite=invite)
        await self.update_sources(tenant_id)
        return {"chat_id": chat_id, "invite": invite, "title": title}

    async def create_report_group(self, tenant_id: int, platform: Platform) -> dict | None:
        """Создать группу-отчётов «{компания} · отчёты по заявкам»."""
        async with get_session() as s:
            t = await repo.get_tenant(s, tenant_id)
        company = (t.company_name if t else "") or "Компания"
        title = f"{company} · отчёты по заявкам"
        worker = self._tenant_worker({
            Platform.telegram: self._tg_workers,
            Platform.max: self._max_workers,
            Platform.whatsapp: self._wa_workers,
        }[platform], tenant_id)
        if not worker or not hasattr(worker, "create_group"):
            return None
        res = await worker.create_group(title)
        if not res or not res.get("chat_id"):
            return None
        invite = res.get("invite", "") or ""
        async with get_session() as s:
            await repo.set_report_chat(s, tenant_id, platform, str(res["chat_id"]), title, invite=invite)
        return {"chat_id": str(res["chat_id"]), "invite": invite, "title": title}

    async def account_groups(self, tenant_id: int, platform: Platform) -> list[dict]:
        """Список групп аккаунта (id+title) — чтобы выбрать источник из своих групп.
        Важно: id из fetch_chats/list совпадает с msg.chat_id (одно id-простр.)."""
        worker = self._tenant_worker({
            Platform.telegram: self._tg_workers,
            Platform.max: self._max_workers,
            Platform.whatsapp: self._wa_workers,
        }[platform], tenant_id)
        if not worker:
            return []
        try:
            return await worker.list_groups()
        except Exception as e:
            log.warning("account_groups %s err: %s", platform, e)
            return []

    async def set_source_chat(self, tenant_id: int, platform: Platform, chat_id: str, title: str):
        """Назначить существующую группу источником и поднять слушатель."""
        async with get_session() as s:
            accounts = await repo.list_accounts(s, tenant_id, platform)
            for a in accounts:
                if a.status == AccountStatus.active:
                    a.is_source = True
            await repo.set_source(s, tenant_id, platform, str(chat_id), title)
        await self.update_sources(tenant_id)

    async def join_source_by_link(self, tenant_id: int, platform: Platform,
                                  invite: str) -> dict | None:
        """Войти в группу-источник ПО ССЫЛКЕ-ПРИГЛАШЕНИЮ живым аккаунтом тенанта и
        сразу назначить её источником (как у Арконы — дал ссылку, аккаунт зашёл).
        None — нет живого аккаунта этой платформы или он не умеет join_group."""
        worker = self._tenant_worker(self._pool_for(platform), tenant_id)
        if not worker or not hasattr(worker, "join_group"):
            return None
        res = await worker.join_group(invite)
        if res and res.get("chat_id"):
            await self.set_source_chat(tenant_id, platform, res["chat_id"],
                                       res.get("title") or "Источник заявок")
        return res

    async def update_sources(self, tenant_id: int):
        """Обновить фильтр источников на живых воркерах тенанта (после смены источника)."""
        tg_src = await self._source_ids(tenant_id, Platform.telegram)
        max_src = await self._source_ids(tenant_id, Platform.max)
        wa_src = await self._wa_source_ids(tenant_id)
        async with get_session() as s:
            src_accs = {a.id for a in await repo.list_accounts(s, tenant_id) if a.is_source}
        for aid, w in self._tg_workers.items():
            if self._acc_tenant.get(aid) == tenant_id and aid in src_accs:
                w.set_sources(tg_src)
        for aid, w in self._max_workers.items():
            if self._acc_tenant.get(aid) == tenant_id and aid in src_accs:
                w.set_sources(max_src)
        for aid, w in self._wa_workers.items():
            if self._acc_tenant.get(aid) == tenant_id and aid in src_accs:
                w.set_sources(wa_src)

    async def import_groups(self, tenant_id: int, platform: Platform = Platform.telegram,
                            smart: bool = True) -> dict:
        """Импорт групп аккаунта тенанта в БД с АВТО-ФИЛЬТРОМ по названию (как Аркона).

        smart=True (по умолчанию): личные/корпоративные/мусорные чаты отбрасываются по
        названию (group_filter), спецтеховые добавляются — с категорией, если имя совпало
        с ключевым словом категории клиента, иначе в общий пул. Так под каждый аккаунт НЕ
        нужно вручную искать группы. smart=False — старое поведение (взять все группы).

        Возвращает статистику: {added, spec, common, dropped, checked}."""
        from app.engine import group_filter
        workers = self._tenant_workers_all(self._pool_for(platform), tenant_id)
        if not workers:
            return {"added": 0, "spec": 0, "common": 0, "dropped": 0,
                    "checked": 0, "listed": 0}
        cats = await self._load_cat_refs(tenant_id)  # CatRef: .id/.name/.keywords
        if smart and not cats:
            # БЕЗ КАТЕГОРИЙ классификация невозможна: КАЖДАЯ группа легла бы в «общие»,
            # и заявка любого типа (трал, манипулятор…) улетала бы во ВСЕ чаты подряд.
            # Засеваем базовые категории спецтехники ДО импорта — тогда группы сразу
            # раскладываются по типам (ЗАЯВКИ НА ТРАЛ → Трал, МАНИПУЛЯТОРЫ → КМУ…).
            async with get_session() as s:
                n = await repo.seed_default_categories(s, tenant_id)
            if n:
                log.info("tenant %s: перед импортом засеяно %d базовых категорий", tenant_id, n)
            cats = await self._load_cat_refs(tenant_id)
        async with get_session() as s:
            sources = {str(x.chat_id) for x in await repo.list_sources(s, tenant_id)}
            rc = await repo.get_report_chat(s, tenant_id)
            skip = sources | ({str(rc.chat_id)} if rc else set())

        added = spec = common = dropped = checked = uni = chs = free_n = 0
        # listed — СКОЛЬКО ЧАТОВ ОТДАЛ МЕССЕНДЖЕР, до всякой фильтрации. Отдельно
        # от checked: тот считает только чаты, которых ещё нет в БД, поэтому на
        # втором и последующих проходах он почти всегда 0 — и завязанный на него
        # ранний выход из цикла догона (auto_import_on_connect) не срабатывал,
        # заставляя догон крутиться полный срок (у WhatsApp это 27 минут).
        listed = 0
        # Импортируем У КАЖДОГО аккаунта СВОИ группы (tag account_id) — чтобы потом
        # рассылать с того аккаунта, который реально в группе, и дедупить общие.
        for acc_id, worker in workers:
            try:
                groups = await worker.list_groups()
            except Exception as e:
                log.warning("tenant %s: список групп аккаунта %s не получен: %s", tenant_id, acc_id, e)
                continue
            listed += len(groups or [])
            async with get_session() as s:
                # Учитываем и строки БЕЗ владельца (account_id=NULL, заведены вручную/
                # из конфига) — иначе импорт добавлял их ВТОРОЙ раз уже с account_id,
                # и заявка уходила в один и тот же чат дважды, съедая лимит групп.
                all_rows = await repo.list_groups(s, tenant_id, platform)
                existing = {g.group_id for g in all_rows
                            if g.account_id == acc_id or g.account_id is None}
                for g in groups:
                    gid = str(g["group_id"])
                    if gid in existing or gid in skip:
                        continue
                    checked += 1
                    title = g.get("title", "") or ""
                    cat_id = None
                    extra: list[int] = []
                    universal = blacklist = crew = free_tech = False
                    if smart:
                        verdict = group_filter.classify_name(title, cats)
                        if verdict == "drop":
                            dropped += 1
                            continue
                        # «ЧС перевозчиков» → только сообщения с тегом #чс.
                        blacklist = verdict == "blacklist"
                        crew = verdict == "crew"   # чат людей, не техники
                        # «Свободная техника» — туда идёт только #свободно, обычная
                        # заявка там неуместна (просьба 04.08).
                        free_tech = verdict == "free"
                        # ВСЕ типы техники из названия, а не только первый: чат
                        # «Аренда Кранов, Автовышек, Манипуляторов» должен получать
                        # все три вида заявок (инцидент охвата, замер 11.08 — 115
                        # таких чатов недобирали профильное молча).
                        if not (blacklist or crew or free_tech):
                            all_cats = group_filter.name_categories(title, cats)
                            if all_cats:
                                cat_id, extra = all_cats[0], all_cats[1:]
                        # «Спецтехника Москва» → получает КАЖДУЮ заявку. Только для
                        # чатов БЕЗ своего профиля: назвал тип — получает свой тип.
                        universal = (not blacklist and not crew and not free_tech
                                     and group_filter.is_universal_name(
                                         title.lower(), has_profile=bool(cat_id)))
                        if cat_id is None and isinstance(verdict, int):
                            cat_id = verdict
                    await repo.add_group(s, tenant_id, platform, gid, title,
                                         account_id=acc_id, category_id=cat_id,
                                         is_universal=universal, is_blacklist=blacklist,
                                         is_crew=crew, is_free_tech=free_tech,
                                         extra_cats=extra)
                    existing.add(gid)
                    added += 1
                    if blacklist:
                        chs += 1
                    elif free_tech:
                        free_n += 1
                    elif universal:
                        uni += 1
                    elif cat_id is not None:
                        spec += 1
                    else:
                        common += 1
        log.info("tenant %s: импорт %s (%d акк.) — проверено %d, добавлено %d (по категориям %d, "
                 "универсальных %d, ЧС %d, свободная техника %d, общих %d), личных/мусора отброшено %d",
                 tenant_id, platform.value, len(workers), checked, added, spec, uni, chs, free_n, common, dropped)
        return {"added": added, "spec": spec, "common": common, "universal": uni,
                "free": free_n, "listed": listed,
                "blacklist": chs, "dropped": dropped, "checked": checked}

    # ------------------------ активность групп (рейтинг) ---------------------
    def _note_activity(self, tenant_id: int, platform: Platform, chat_id: str):
        """Сохранить факт входящего сообщения (sync, дёшево). Реальная запись — в БД
        при сбросе буфера; в памяти висит только дельта за последние секунды."""
        key = (tenant_id, platform)
        buf = self._activity_buf.setdefault(key, {})
        buf[str(chat_id)] = buf.get(str(chat_id), 0) + 1

    def _activity_hook(self, tenant_id: int, platform: Platform):
        """Колбэк для адаптеров: считает каждое входящее сообщение чата."""
        def _hook(chat_id: str):
            self._note_activity(tenant_id, platform, chat_id)
        return _hook

    async def _flush_activity(self):
        """Сбросить накопленные счётчики в БД (рейтинг переживает рестарт)."""
        if not self._activity_buf:
            return
        buf, self._activity_buf = self._activity_buf, {}
        try:
            async with get_session() as s:
                for (tenant_id, platform), counts in buf.items():
                    await repo.bump_activity(s, tenant_id, platform, counts)
        except Exception as e:
            log.warning("не удалось записать активность: %s", e)

    async def _poll_wa_activity(self):
        """Забрать счётчики входящих из WhatsApp-воркера (он их обнуляет при чтении)."""
        for acc_id, w in list(self._wa_workers.items()):
            tenant_id = self._acc_tenant.get(acc_id)
            if not tenant_id or not hasattr(w, "pop_activity"):
                continue
            try:
                counts = await w.pop_activity()
            except Exception as e:
                # если воркер лежит, рейтинг WhatsApp тихо не копится — а по нему
                # отсеиваются мёртвые группы; пусть это будет видно в логе
                log.debug("WA acc=%s: активность не забрана (%s)", acc_id, e)
                continue
            for jid, n in (counts or {}).items():
                for _ in range(1):
                    key = (tenant_id, Platform.whatsapp)
                    buf = self._activity_buf.setdefault(key, {})
                    buf[str(jid)] = buf.get(str(jid), 0) + int(n)

    async def _heartbeat_loop(self):
        """Пульс + самолечение (как watchdog у Арконы).

        Раз в 30с пишем метку времени в data/heartbeat.txt — сторож по ней видит
        зависший event-loop и перезапускает процесс. Заодно раз в 5 минут повторяем
        подъём воркеров: если при старте не было сети (типичный случай сразу после
        включения ПК) или канал отвалился — он поднимется сам, без рук.
        """
        tick = 0
        write_heartbeat()   # сразу, ДО первого сна — см. пояснение в write_heartbeat
        while True:
            try:
                await asyncio.sleep(30)
                tick += 1
                write_heartbeat()
                # КАЖДЫЕ 30с: уже поднятые WhatsApp-аккаунты, умершие ПОСЛЕ старта
                # (self._wa_workers их иначе считал бы живыми вечно — см. _wa_health_check).
                try:
                    await self._wa_health_check()
                except Exception as e:
                    log.warning("WA health-check: %s", e)
                # КАЖДЫЕ 30с: поднимаем упавший/только что созданный кабинет-бот.
                # Раньше это делалось раз в 5 минут — и клиент, создавший бота или
                # словивший обрыв, до 5 минут жал /start в пустоту. Проверка дешёвая
                # (start_tenant_bot идемпотентен и выходит сразу, если бот жив).
                # ДВА РАЗНЫХ СПИСКА, и путать их нельзя:
                #   legacy — конторы со СВОИМ кабинет-ботом; только их бот и надо
                #            поднимать, у остальных бота нет по определению;
                #   active — все конторы, которые движок обязан обслуживать. По
                #            старой выборке контора без своего бота была бы
                #            невидима: её воркеры рассылки не поднялись бы вовсе.
                async with get_session() as s:
                    legacy = await repo.all_tenants_with_bot(s)
                    tenants = await repo.all_active_tenants(s)
                from app.tenant.runner import RUNNER
                for t in legacy:
                    try:
                        if not RUNNER.is_bot_live(t.id):
                            async with get_session() as s2:
                                token = await repo.get_client_bot_token(s2, t.id)
                            if token and await RUNNER.start_tenant_bot(t.id, token):
                                log.info("самопроверка: кабинет тенанта %s поднят заново", t.id)
                    except Exception as e:
                        log.warning("самопроверка кабинета %s: %s", t.id, e)
                # РАЗ В 5 МИНУТ: тяжёлая проверка воркеров рассылки (переподключение
                # аккаунтов). Держим редко — start_tenant дёргает MAX/TG-сессии.
                if tick % 10 == 0:
                    for t in tenants:
                        try:
                            n = await self.start_tenant(t.id)   # идемпотентно
                            log.debug("самопроверка: тенант %s — воркеров %s", t.id, n)
                        except Exception as e:
                            log.warning("самопроверка тенанта %s: %s", t.id, e)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("heartbeat loop: %s", e)

    async def _activity_loop(self):
        """Автономный фон: раз в минуту сбрасывает активность в БД, раз в сутки
        подводит итог (топ живых групп в чат-отчётов) и чистит старые срезы."""
        # Отметку «сводка за день отправлена» держим НА ДИСКЕ: раньше она жила в
        # локальной переменной и после каждого рестарта отчёт уходил заново
        # (супервизор перезапускает движок — клиент получал дубли сводок).
        stamp_path = os.path.join(_STATE_DIR, "daily_report.txt")
        # Отдельная отметка для суточного обхода групп. НЕ привязана к
        # DAILY_REPORT_HOUR намеренно: сервис живёт на ПК владельца, который ночью
        # выключен, — привязка к 22:00 означала бы, что обход не выполняется вовсе.
        # Здесь условие «календарный день сменился», поэтому проход случается в
        # первый же рабочий час после включения.
        groups_stamp = os.path.join(_STATE_DIR, "groups_refresh.txt")
        leads_stamp = os.path.join(_STATE_DIR, "leads_harvest.txt")
        # Своя отметка у дайджеста контактов: он теперь уходит в LEAD_DIGEST_HOUR
        # (19:00), а не вместе с блоком 22:00, и общая отметка daily_report.txt
        # означала бы «сегодня уже было» для обоих сразу.
        lead_digest_stamp = os.path.join(_STATE_DIR, "lead_digest.txt")
        maxver_stamp = os.path.join(_STATE_DIR, "max_lib_update.txt")

        def _stamp_read(path: str) -> str:
            try:
                with open(path, encoding="utf-8") as f:
                    return f.read().strip()
            except Exception:
                return ""

        def _stamp_write(path: str, value: str) -> None:
            try:
                os.makedirs(_STATE_DIR, exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(value)
            except Exception:
                pass

        def _last_sent() -> str:
            return _stamp_read(stamp_path)

        ticks = 0
        while True:
            try:
                await asyncio.sleep(60)
                ticks += 1
                await self._poll_wa_activity()
                await self._flush_activity()
                # Заявки, отложенные на ночь: рабочее окно началось — рассылаем.
                # Проверяем каждую минуту, чтобы утренние заявки уходили вовремя,
                # а не «когда-нибудь в течение часа».
                await self.flush_delayed_requests()
                # Ответы людей на заявки (выключено по умолчанию).
                await self.collect_replies()
                # Присмотр за живостью Telegram/MAX (выключено по умолчанию).
                await self.check_channels_alive()
                today = _dt.date.today().isoformat()
                # Суточный обход чатов всех аккаунтов. ticks >= 5 — даём каналам
                # подняться и не мешаем авто-подбору при старте (тот и так идёт
                # при подключении аккаунта). Отметку пишем ДО прохода: сбой
                # посреди обхода не должен запускать его по кругу каждую минуту.
                if ticks >= 5 and _stamp_read(groups_stamp) != today:
                    _stamp_write(groups_stamp, today)
                    self._spawn(self.daily_group_refresh())
                # Суточная проверка версии клиентской библиотеки MAX (просьба
                # владельца 17.08 «автообновление включи»). MAX периодически
                # поднимает минимально допустимую версию приложения и начинает
                # отбивать вход («Приложение устарело» / client.unsupported-
                # version) — лечится только обновлением maxapi-python. 17.08
                # из-за этого встали все MAX-номера и чинилось руками.
                # Отметку пишем ДО проверки: сбой сети не должен дёргать pip
                # каждую минуту.
                if ticks >= 5 and _stamp_read(maxver_stamp) != today:
                    _stamp_write(maxver_stamp, today)
                    self._spawn(self._check_max_lib_update())
                # Суточный сбор контактов из рабочих чатов по всем мессенджерам.
                # Отдельная отметка и отдельный запуск: обход групп ходит по
                # спискам чатов, а этот читает истории — операции разной цены,
                # и падение одной не должно отменять другую.
                # Реферальные напоминания — раз в сутки, выключено по умолчанию.
                if ticks >= 6:
                    try:
                        await self.send_referral_nudges()
                    except Exception as _e:
                        log.warning('реферальные напоминания: %s', _e)
                if ticks >= 7 and _stamp_read(leads_stamp) != today:
                    _stamp_write(leads_stamp, today)
                    self._spawn(self.daily_lead_harvest())
                # ДАЙДЖЕСТ КОНТАКТОВ — в 19:00, отдельно от блока 22:00.
                # Условие на leads_stamp, а не только ticks: дайджест показывает
                # собранное СЕГОДНЯ и обгонять сбор не должен. Раньше порядок
                # держался на «ticks >= 7 против ticks >= 9», то есть на двух
                # минутах разницы; при старте сервиса вечером этого мало —
                # сбор идёт по историям чатов и живёт дольше.
                if (_stamp_read(lead_digest_stamp) != today
                        and _stamp_read(leads_stamp) == today
                        and _dt.datetime.now().hour >= LEAD_DIGEST_HOUR):
                    _stamp_write(lead_digest_stamp, today)
                    # НИЧЕГО НЕ ОТПРАВЛЯЕТ ЛЮДЯМ: уходит выгрузка владельцу
                    # сервиса и кнопка «Разослать». Не нажал — не ушло ни одного
                    # холодного сообщения (решение 10.08, не менять молча).
                    self._spawn(self.daily_lead_digest_all())
                # ticks >= 9 — строго ПОЗЖЕ суточного сбора контактов (ticks >= 7):
                # дайджест показывает то, что собрано сегодня, и обгонять сбор ему
                # нельзя. При запуске сервиса поздно вечером оба условия по времени
                # выполняются сразу, и без этого порядка владелец получил бы
                # вчерашнюю выгрузку.
                if (_last_sent() != today and ticks >= 9
                        and _dt.datetime.now().hour >= DAILY_REPORT_HOUR):
                    try:
                        os.makedirs(_STATE_DIR, exist_ok=True)
                        with open(stamp_path, "w", encoding="utf-8") as f:
                            f.write(today)
                    except Exception:
                        pass
                    await self._daily_activity_report()
                    # Суточная СВОДКА ЗАЯВОК владельцу-админу прямо в кабинет-бот
                    # (в 22:00): сколько заявок сделали все менеджеры суммарно.
                    self._spawn(self._daily_manager_digest())
                    # Освежаем историю ровно раз в сутки, тем же признаком: заодно
                    # закрываем дыры за время, когда сервис был выключен.
                    self._spawn(self.refresh_all_history())
                    # Дайджеста контактов здесь БОЛЬШЕ НЕТ — он переехал на
                    # LEAD_DIGEST_HOUR (19:00), см. блок выше. Рассылка лидам
                    # по-прежнему идёт ТОЛЬКО по кнопке владельца (решение 10.08):
                    # до этого тут стоял _lead_pipeline_reported, который слал
                    # холодные сообщения сам, без спроса, с личного номера.
            except asyncio.CancelledError:
                await self._flush_activity()   # не терять хвост при остановке
                raise
            except Exception as e:
                log.warning("activity loop: %s", e)

    async def _daily_manager_digest(self):
        """В 22:00 — сводка заявок за день КАЖДОМУ владельцу-админу прямо в кабинет-бот
        (не в чат). Всего заявок, закрыто/открыто, разбивка по менеджерам."""
        try:
            async with get_session() as s:
                tenants = await repo.all_active_tenants(s)
            from app.tenant.runner import RUNNER
            for t in tenants:
                async with get_session() as s:
                    stats = await repo.manager_stats(s, t.id, days=1)
                    names = {}
                    for row in stats:
                        names[row["manager_tg_id"]] = await repo.manager_name(
                            s, t.id, row["manager_tg_id"])
                total = sum(r["total"] for r in stats)
                if total == 0:
                    continue  # без заявок за день не тревожим
                closed = sum(r["closed"] for r in stats)
                # СКОЛЬКО РЕАЛЬНО РАЗОСЛАНО. Раньше в сводке стоял только средний
                # охват («охват 32 гр»), и на вопрос «сколько сообщений ушло за
                # день» ответа не было — а это главная цифра, ради которой сервис
                # и покупают. delivered_sum уже считался, просто не показывался.
                sent = sum(r.get("delivered_sum", 0) for r in stats)
                lines = [f"📊 <b>Итоги за день</b> — {_dt.date.today().strftime('%d.%m.%Y')}",
                         f"Заявок: <b>{total}</b> · закрыто <b>{closed}</b> · "
                         f"открыто <b>{total - closed}</b>",
                         f"Разослано сообщений: <b>{sent}</b>\n"]
                if len(stats) > 1 or (stats and stats[0]["manager_tg_id"] is not None):
                    lines.append("<b>По менеджерам:</b>")
                    for r in stats:
                        nm = names.get(r["manager_tg_id"], "—")
                        lines.append(f"• {nm}: {r['total']} заяв. (✅ {r['closed']} / "
                                     f"⏳ {r['open']}) → <b>{r.get('delivered_sum', 0)}</b> "
                                     f"сообщений")
                # ОТКЛИКИ — главная строка сводки, если отслеживание включено.
                # Всё выше говорит, сколько мы поработали; это — был ли толк.
                try:
                    async with get_session() as s:
                        if await repo.get_track_replies(s):
                            fresh = await repo.new_replies(s, t.id)
                            if fresh:
                                lines.append(f"\n💬 <b>Ответили на заявки: {len(fresh)}</b>")
                                for r in fresh[:8]:
                                    who = _html(r.author or "без имени")
                                    where = _html((r.chat_title or r.chat_id)[:34])
                                    txt = _html((r.text or "")[:90])
                                    lines.append(f"• <b>{who}</b> · {where}\n  «{txt}»")
                                if len(fresh) > 8:
                                    lines.append(f"…и ещё {len(fresh) - 8}")
                                await repo.mark_replies_notified(s, [r.id for r in fresh])
                except Exception as e:
                    log.warning("отклики в сводку не попали (тенант %s): %s", t.id, e)
                lines.append("\nПодробнее и за неделю/месяц — «📈 Статистика».")
                try:
                    await RUNNER.send_to_tenant_owner(t.id, "\n".join(lines))
                except Exception as e:
                    log.warning("суточная сводка тенанту %s не ушла: %s", t.id, e)
        except Exception as e:
            log.warning("суточная сводка по менеджерам: %s", e)

    async def _daily_activity_report(self):
        """Ежедневный анализ: сколько групп признано активными, топ живых чатов.

        РЕЗУЛЬТАТ ТОЛЬКО В ЛОГ. Раньше уходил клиенту в кабинет («📊 Ежедневный
        рейтинг групп … Заявки уходят в первую очередь в самые активные чаты») —
        сообщение каждый день, ничего от клиента не требует и ни на что не влияет:
        порядок чатов движок выбирает сам. Просьба владельца 13.08 — убрать из
        кабинетов; в сводке для него это тоже не нужно.

        Функцию НЕ удаляем: помимо отчёта она вызывает repo.cleanup_activity —
        суточную чистку счётчиков активности. Без этого вызова таблица растёт.
        """
        try:
            async with get_session() as s:
                tenants = await repo.all_active_tenants(s)
            for t in tenants:
                lines = []
                async with get_session() as s:
                    tset = await repo.get_activity_settings(s, t.id)
                    for platform in (Platform.max, Platform.telegram, Platform.whatsapp):
                        act = await repo.activity_map(s, t.id, platform)
                        if not act:
                            continue
                        groups = {g.group_id: g for g in await repo.list_groups(s, t.id, platform)}
                        mine = {gid: v for gid, v in act.items() if gid in groups}
                        if not mine:
                            continue
                        thr_p = tset["active_min_profile"]
                        hot = [g for g, v in mine.items() if v >= thr_p]
                        top = sorted(mine.items(), key=lambda kv: kv[1], reverse=True)[:5]
                        top_txt = "\n".join(
                            f"    • {(groups[g].title or g)[:32]} — {v:.0f}/сут" for g, v in top)
                        lines.append(f"  {platform.value}: активных {len(hot)} из "
                                     f"{len(mine)}\n{top_txt}")
                    await repo.cleanup_activity(s)
                if lines:
                    log.info("tenant %s: рейтинг активности групп\n%s",
                             t.id, "\n".join(lines))
        except Exception as e:
            log.warning("дневной отчёт активности: %s", e)

    async def _send_plain_report(self, tenant_id: int, text: str):
        """Предупреждение/сводка владельцу конторы.

        В ЭТОМ ПРОДУКТЕ чата отчётов нет — пишем владельцу ПРЯМО В БОТ. Если чат
        отчётов всё-таки настроен (совместимость), дублируем и туда."""
        await self._dm_owner(tenant_id, text)
        async with get_session() as s:
            rc = await repo.get_report_chat(s, tenant_id)
        if not rc:
            return
        worker = self._tenant_worker(self._pool_for(rc.platform), tenant_id)
        if not worker:
            return
        try:
            await worker.broadcast(text, [rc.chat_id], delay=(0, 0))
        except Exception as e:
            log.warning("tenant %s: отчёт не отправлен: %s", tenant_id, e)

    async def bootstrap_activity(self, tenant_id: int, platform: Platform, days: int = 7):
        """СРАЗУ ПОСЛЕ ПОДКЛЮЧЕНИЯ прочитать историю чатов и посчитать, сколько в них
        сообщений в сутки. Без этого рейтинг «живых» групп набирался бы неделю, и всё
        это время заявки уходили бы в мёртвые чаты наравне с активными.
        """
        await self.sync_history(tenant_id, platform, days=days, reason="стартовый подсчёт")

    async def sync_history(self, tenant_id: int, platform: Platform, days: int = 7,
                           reason: str = "обновление") -> int:
        """Перечитать историю чатов и записать активность за ПРОШЕДШИЕ сутки.

        Идемпотентно: счётчики за день ЗАМЕНЯЮТСЯ (а не прибавляются), поэтому
        повторный проход не удваивает статистику и обновлённые данные вытесняют
        устаревшие. Сегодняшний день не трогаем — его считает живой счётчик
        входящих, иначе история и счётчик сложились бы в двойные цифры.

        Зачем повторять ежедневно: без этого сутки простоя сервиса выглядят как
        сутки полной тишины во всех чатах, и живые группы разом становятся
        «мёртвыми». Перечитанная история это лечит.

        Возвращает число чатов, по которым статистика обновилась.
        """
        worker_pool = self._pool_for(platform)
        workers = self._tenant_workers_all(worker_pool, tenant_id)
        if not workers:
            return 0
        by_acc = {aid: w for aid, w in workers}
        if not any(hasattr(w, "history_counts") for w in by_acc.values()):
            return 0      # канал не отдаёт историю (WhatsApp) — считаем только вживую
        today = _dt.date.today()
        since = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)
        async with get_session() as s:
            groups = await repo.list_groups(s, tenant_id, platform)
        todo = [g for g in groups if not g.disabled and g.account_id is not None]
        if not todo:
            return 0
        log.info("tenant %s: %s активности %s — %d чатов",
                 tenant_id, reason, platform.value, len(todo))
        done = 0
        for g in todo:
            w = by_acc.get(g.account_id)
            if not w or not hasattr(w, "history_counts"):
                continue
            try:
                counts = await w.history_counts(g.group_id, since)
            except Exception as e:
                log.debug("история %s: %s", g.group_id, e)
                continue
            past = {day: n for day, n in (counts or {}).items() if day < today}
            if past:
                async with get_session() as s:
                    for day, n in past.items():
                        await repo.set_activity_day(s, tenant_id, platform,
                                                    {g.group_id: n}, day=day)
                done += 1
            await asyncio.sleep(1.0)   # бережно к лимитам мессенджера
        log.info("tenant %s: %s %s готово — статистика по %d чатам",
                 tenant_id, reason, platform.value, done)
        return done

    async def refresh_all_history(self, days: int = 3) -> None:
        """Ежесуточный проход по всем тенантам и каналам: освежить историю."""
        async with get_session() as s:
            tenants = await repo.all_active_tenants(s)
        for t in tenants:
            for platform in (Platform.telegram, Platform.max):
                try:
                    await self.sync_history(t.id, platform, days=days,
                                            reason="суточное обновление")
                except Exception as e:
                    log.warning("обновление истории %s/%s: %s", t.id, platform.value, e)

    async def daily_group_refresh(self) -> dict:
        """РАЗ В СУТКИ заново читать список чатов КАЖДОГО аккаунта.

        Зачем: подбор групп раньше выполнялся только в момент подключения аккаунта.
        Человек вступает в новые профильные чаты постоянно — и они не попадали в
        рассылку, пока владелец не нажимал кнопку вручную. Теперь подхватываются сами.

        Импорт идемпотентен (уже известные строки пропускаются), поэтому повторный
        проход не плодит дублей и не возвращает то, что владелец убрал: убранная
        группа остаётся в БД как disabled и импортом считается уже известной.
        Ручную разметку не трогаем — за это отвечает role_locked в recheck_groups.
        """
        async with get_session() as s:
            tenants = await repo.all_active_tenants(s)
        total_new = 0
        total_gone = 0
        per_tenant: dict[int, int] = {}
        for t in tenants:
            added_here = 0
            gone_here: list[str] = []
            for platform in (Platform.telegram, Platform.max, Platform.whatsapp):
                try:
                    st = await self.import_groups(t.id, platform)
                    added_here += st.get("added", 0)
                    # Сверку «нас выкинули» делаем ПОСЛЕ импорта: свежедобавленные
                    # чаты уже есть в live-списке и под отключение не попадут.
                    gone_here += await self.prune_left_groups(t.id, platform)
                    await self.recheck_groups(t.id, platform)
                except Exception as e:
                    log.warning("суточный обход групп %s/%s: %s", t.id, platform.value, e)
                # Пауза между каналами: три подряд выгрузки списка чатов на одном
                # аккаунте — заметная нагрузка на мессенджер, а спешить некуда.
                await asyncio.sleep(2)
            if added_here:
                per_tenant[t.id] = added_here
                total_new += added_here
                log.info("tenant %s: суточный обход групп — добавлено %d новых", t.id, added_here)
            total_gone += len(gone_here)
            # Сообщаем владельцу ТОЛЬКО когда есть что сообщить: молчаливое
            # ежедневное «новых нет» — это шум, от которого отписываются.
            if added_here or gone_here:
                parts = ["🔄 Ежедневная проверка чатов."]
                if added_here:
                    parts.append(f"\n\n➕ Новых рабочих групп: {added_here} — уже в рассылке.")
                if gone_here:
                    # Выход из чата почти всегда означает, что админ выгнал за
                    # нерелевантные заявки. Владельцу это надо знать сразу — это
                    # потерянный канал сбыта, а не техническая мелочь.
                    lst = "\n".join(f"• {t_}" for t_ in gone_here[:10])
                    more = f"\n…и ещё {len(gone_here) - 10}" if len(gone_here) > 10 else ""
                    parts.append(
                        f"\n\n➖ Аккаунт больше не состоит в {len(gone_here)} чатах — "
                        f"рассылку в них выключил:\n{lst}{more}"
                        f"\n\nЕсли вас удалил админ — обычно это из-за заявок не по теме чата. "
                        f"Проверьте роли: «Группы и категории» → «Кому что слать»."
                    )
                parts.append("\n\nПосмотреть и поправить: «Группы и категории» → "
                             "«Проверить и поправить получателей».")
                self._spawn(self._send_plain_report(t.id, "".join(parts)))
        return {"tenants": len(tenants), "new_groups": total_new,
                "gone_groups": total_gone, "per_tenant": per_tenant}

    # доля пропавших чатов, выше которой считаем это сбоем выгрузки, а не киком
    _PRUNE_MAX_SHARE = 0.5

    # Настройка «следить за живостью Telegram/MAX». Выключено по умолчанию:
    # включает владелец сервиса на экране «Готово к запуску».
    WATCH_CHANNELS_KEY = "watch_channels"

    async def _check_max_lib_update(self) -> dict:
        """Суточная проверка: не вышла ли свежая версия клиентской библиотеки MAX.

        Обновляем ТОЛЬКО пакет на диске. Процесс сам НЕ перезапускаем: рестарт
        посреди рассылки рвёт её (боевой случай 15.08 — «успели отправить 67 из
        114»), поэтому момент перезапуска выбирает человек. Владельцу сервиса
        уходит одно сообщение с прямой инструкцией.
        """
        from app.engine import max_autoupdate
        try:
            res = await max_autoupdate.check_and_update_async()
        except Exception as e:
            log.warning("проверка обновления MAX-библиотеки не удалась: %s", e)
            return {"error": str(e)}
        if res.get("updated"):
            old_v = _html(res.get("installed", "?"))
            new_v = _html(res.get("latest", "?"))
            await self._dm_service_owner(
                f"🔄 <b>Обновил библиотеку MAX</b>: {old_v} → {new_v}.\n\n"
                "MAX периодически перестаёт пускать старых клиентов «Приложение "
                "устарело» — это оно и лечит.\n\n"
                "⚠️ Чтобы новая версия заработала, нужен <b>перезапуск</b>. Сам не "
                "перезапускаю: если сейчас идёт рассылка, она оборвётся. "
                "Перезапустите, когда будет удобно.")
        elif res.get("error"):
            log.warning("MAX-библиотека не обновилась: %s", res["error"])
        return res

    async def check_channels_alive(self) -> int:
        """Заметить упавшие Telegram/MAX-каналы и сказать об этом владельцу.

        Для WhatsApp такой присмотр давно есть (_poll_wa_activity), а Telegram и
        MAX молчали: сессия слетает — рассылка по каналу просто перестаёт идти, и
        клиент узнаёт об этом сам, потеряв день-другой. Для сервиса, который
        продаётся как «заявки уходят сами», это худший из возможных отказов —
        незаметный.

        Возвращает, о скольких падениях сообщили. Пишем ОДИН раз на падение
        (кулдаун в _should_notify) и обязательно сообщаем, когда канал вернулся:
        иначе бот выглядит вестником беды, который никогда не приносит хороших
        новостей.
        """
        async with get_session() as s:
            if (await repo.get_setting(s, self.WATCH_CHANNELS_KEY, "0")) != "1":
                return 0
            tenants = await repo.all_active_tenants(s)
        told = 0
        for t in tenants:
            async with get_session() as s:
                accounts = await repo.list_accounts(s, t.id)
            for acc in accounts:
                if acc.platform == Platform.whatsapp:
                    continue                    # у WhatsApp свой присмотр
                if acc.status != AccountStatus.active:
                    continue                    # не залогинен — это не падение
                key = f"chan:{acc.id}"
                live = self.account_live(acc.id, acc.platform)
                if live:
                    # Вернулся — закрываем тему, если раньше тревожили.
                    if self._notify_state.get(key) is not None:
                        self._notify_state.pop(key, None)
                        self._spawn(self._send_plain_report(
                            t.id,
                            f"🟢 {acc.platform.value.capitalize()} {acc.phone} снова в "
                            "сети — рассылка по нему пошла, делать ничего не нужно."))
                    continue
                if not self._should_notify(key):
                    continue
                told += 1
                log.warning("tenant %s: канал %s (%s) не работает — предупреждаю",
                            t.id, acc.platform.value, acc.phone)
                self._spawn(self._send_plain_report(
                    t.id,
                    f"🔴 {acc.platform.value.capitalize()} {acc.phone} не работает — "
                    "заявки по этому номеру сейчас НЕ уходят.\n\n"
                    "Обычно это значит, что сессия слетела: такое бывает, если "
                    "вы вышли из аккаунта на телефоне или сменили пароль.\n"
                    "Подключить заново: «📱 Подключить аккаунт» в кабинете — "
                    "минута по номеру телефона.\n\n"
                    "Остальные ваши каналы работают как обычно."))
        return told

    def _reply_hook(self, tenant_id: int):
        """Обработчик «человек ответил на наше сообщение» для Telegram.

        В отличие от WhatsApp, где ответы копит воркер, а мы забираем их пачкой,
        Telethon живёт в этом же процессе — сопоставляем сразу. Ошибки гасим:
        подсчёт откликов ни при каких условиях не должен ломать приём заявок.
        """
        async def _hook(ev: dict):
            try:
                async with get_session() as s:
                    if not await repo.get_track_replies(s):
                        return
                    src = await repo.match_reply(s, Platform.telegram,
                                                 ev.get("chat_id", ""),
                                                 ev.get("quoted_ref", ""))
                    if src is None:
                        return          # ответили не на нашу заявку
                    titles = {g.group_id: g.title for g in
                              await repo.list_groups(s, src.tenant_id, Platform.telegram)}
                    added = await repo.add_reply(
                        s, src.tenant_id, Platform.telegram, ev.get("chat_id", ""),
                        ev.get("reply_ref", ""), request_msg_id=src.request_msg_id,
                        author=ev.get("author", ""), author_id=ev.get("author_id", ""),
                        text=ev.get("text", ""),
                        chat_title=titles.get(str(ev.get("chat_id", "")), ""))
                    if added:
                        src.replies = int(src.replies or 0) + 1
                        log.info("tenant %s: отклик на заявку из Telegram (%s)",
                                 src.tenant_id, ev.get("author", "")[:40])
            except Exception as e:
                log.debug("отклик Telegram не учтён: %s", e)
        return _hook

    async def send_referral_nudges(self) -> int:
        """Рассказать про реферальную программу тем, кто уже увидел пользу.

        Момент выбран не случайно: человек неделю пользуется сервисом и видел
        свои цифры. До этого «порекомендуйте нас» — просьба к незнакомцу, после —
        про нас уже забыли. Пишем ОДИН раз за всё время.
        """
        async with get_session() as s:
            days = await repo.get_referral_nudge_days(s)
            if days <= 0:
                return 0
            due = await repo.tenants_due_referral_nudge(s, days)
        if not due:
            return 0
        from app.tenant import runner as _runner
        sent = 0
        for t in due:
            try:
                async with get_session() as s:
                    stats = await repo.manager_stats(s, t.id, days=days)
                total = sum(r["total"] for r in stats)
                msgs = sum(r.get("delivered_sum", 0) for r in stats)
                bot_at = _runner.MAIN_BOT_USERNAME or ""
                link = (f"https://t.me/{bot_at}?start=ref_{t.id}" if bot_at else "")
                text = (
                    f"🤝 <b>За {days} дней вы разослали {total} заявок "
                    f"в {msgs} сообщений.</b>\n\n"
                    f"Если сервис оказался полезен — расскажите о нём знакомым "
                    f"из спецтехники. За каждого, кто оплатит по вашей ссылке, "
                    f"вам идёт <b>{repo.REFERRAL_PERCENT}%</b> с его платежей.\n\n"
                    + (f"Ваша ссылка:\n<code>{link}</code>\n\n" if link else "")
                    + "Статистика приглашений — в главном боте, «🤝 Реферальная программа»."
                )
                await _runner.RUNNER.send_to_tenant_owner(t.id, text)
                async with get_session() as s:
                    await repo.mark_referral_nudge_sent(s, t.id)
                sent += 1
            except Exception as e:
                log.warning("реферальное напоминание тенанту %s не ушло: %s", t.id, e)
        if sent:
            log.info("реферальных напоминаний отправлено: %d", sent)
        return sent

    async def collect_replies(self) -> int:
        """Собрать ответы людей на разосланные заявки. Возвращает сколько новых.

        Это единственный показатель РЕЗУЛЬТАТА: всё остальное (сколько чатов,
        сколько сообщений) говорит лишь о проделанной работе. Пока отслеживание
        выключено — не ходим никуда и не пишем в БД.
        """
        async with get_session() as s:
            if not await repo.get_track_replies(s):
                return 0
        found = 0
        for acc_id, worker in list(self._wa_workers.items()):
            if not getattr(worker, "started", False):
                continue
            try:
                rows = await worker.fetch_replies()
            except Exception as e:
                log.debug("ответы WhatsApp acc=%s: %s", acc_id, e)
                continue
            if not rows:
                continue
            tid = self._acc_tenant.get(acc_id)
            if not tid:
                continue
            async with get_session() as s:
                titles = {g.group_id: g.title for g in
                          await repo.list_groups(s, tid, Platform.whatsapp)}
                for r in rows:
                    # Отвечали ли ИМЕННО на нашу заявку. Чужие переписки в чате
                    # нас не касаются — иначе «отклики» превратятся в счётчик
                    # чужой болтовни и потеряют всякий смысл.
                    src = await repo.match_reply(s, Platform.whatsapp,
                                                 r["chat_id"], r["quoted_ref"])
                    if src is None:
                        continue
                    added = await repo.add_reply(
                        s, src.tenant_id, Platform.whatsapp, r["chat_id"],
                        r["reply_ref"], request_msg_id=src.request_msg_id,
                        author=r.get("author", ""), author_id=r.get("author_id", ""),
                        text=r.get("text", ""),
                        chat_title=titles.get(r["chat_id"], ""))
                    if added:
                        src.replies = int(src.replies or 0) + 1
                        found += 1
        if found:
            log.info("получено откликов на заявки: %d", found)
        return found

    async def flush_delayed_requests(self) -> int:
        """Разослать заявки, дождавшиеся конца тихих часов. Возвращает сколько ушло.

        Каждую заявку прогоняем через обычный handle_request — той же дорогой,
        что и днём, чтобы отложенная рассылка не оказалась второй реализацией со
        своими багами. Отметку «отправлено» ставим ДО рассылки: если движок
        упадёт на середине, заявка не уйдёт по второму кругу при следующем тике.
        """
        try:
            async with get_session() as s:
                due = await repo.due_delayed_requests(s)
                if not due:
                    return 0
                items = [(r.id, r.tenant_id, r.chat_id, r.message_id, r.text,
                          r.manager_tg_id, r.source_account_id) for r in due]
                for row_id, *_ in items:
                    await repo.mark_delayed_sent(s, row_id)
        except Exception as e:
            log.warning("отложенные заявки: не удалось прочитать очередь: %s", e)
            return 0

        sent = 0
        for row_id, tid, chat_id, msg_id, text, mgr, src_acc in items:
            try:
                notice = ("🌅 Доброе утро! Рассылаю заявку, которую вы оставили ночью:\n\n"
                          f"{(text or '')[:120]}…")
                await self._send_plain_report(tid, notice)
            except Exception:
                pass                      # уведомление не критично, рассылка важнее
            try:
                await self.handle_request(tid, chat_id, msg_id, text,
                                          source_account_id=src_acc,
                                          manager_tg_id=mgr)
                sent += 1
            except Exception as e:
                log.warning("отложенная заявка %s (тенант %s) не разослана: %s",
                            row_id, tid, e)
        if sent:
            log.info("разослано отложенных заявок: %d", sent)
        return sent

    async def prune_left_groups(self, tenant_id: int, platform: Platform) -> list[str]:
        """Отключить чаты, из которых аккаунт ВЫШЕЛ или был УДАЛЁН админом.

        Суточный обход раньше умел только добавлять новые чаты. Обратное событие —
        нас выкинули — не замечалось вообще: строка оставалась активной, и бот
        продолжал слать в группу, где его уже нет. Инцидент 10.08: админ группы
        «ТРАЛЫ ПЛОЩАДКИ БОРТЫ RF» удалил номер клиента, а чат ещё сутки числился
        рабочим и занимал место в лимите групп на заявку.

        Сверяем живой список чатов аккаунта с базой; чего в мессенджере больше нет —
        отключаем. Строки без account_id (заведены владельцем вручную) не трогаем:
        их в выгрузке аккаунта и не должно быть.

        ПРЕДОХРАНИТЕЛЬ. Пустой список чатов — это почти всегда неподнятая сессия, а
        не выход из всех групп разом; такой ответ игнорируем. Если пропало больше
        половины чатов аккаунта, тоже не трогаем и пишем в лог: массовая пропажа
        похожа на сбой выгрузки, а отключить сотню рабочих групп по ошибке дороже,
        чем сутки подождать. Возвращает названия отключённых.
        """
        workers = self._tenant_workers_all(self._pool_for(platform), tenant_id)
        if not workers:
            return []
        gone_titles: list[str] = []
        for acc_id, worker in workers:
            try:
                live = await worker.list_groups()
            except Exception as e:
                log.warning("tenant %s: сверка чатов аккаунта %s не удалась: %s",
                            tenant_id, acc_id, e)
                continue
            live_ids = {str(g["group_id"]) for g in (live or [])}
            if not live_ids:
                log.info("tenant %s/%s: аккаунт %s вернул пустой список чатов — "
                         "сверку пропускаю", tenant_id, platform.value, acc_id)
                continue
            async with get_session() as s:
                rows = [g for g in await repo.list_groups(s, tenant_id, platform)
                        if g.account_id == acc_id and not g.disabled]
                missing = [g for g in rows if g.group_id not in live_ids]
                if not missing:
                    continue
                share = len(missing) / max(len(rows), 1)
                if share > self._PRUNE_MAX_SHARE:
                    log.warning(
                        "tenant %s/%s: у аккаунта %s пропало %d из %d чатов (%.0f%%) — "
                        "похоже на сбой выгрузки, ничего не отключаю",
                        tenant_id, platform.value, acc_id, len(missing), len(rows),
                        share * 100)
                    continue
                for g in missing:
                    g.disabled = True
                    gone_titles.append(g.title or g.group_id)
                log.info("tenant %s/%s: аккаунт %s покинул %d чатов, отключены: %s",
                         tenant_id, platform.value, acc_id, len(missing), gone_titles)
        return gone_titles

    async def recheck_groups(self, tenant_id: int, platform: Platform | None = None) -> list[str]:
        """Перепроверить УЖЕ добавленных получателей текущим фильтром названий.

        Нужно, потому что фильтр применялся только в момент импорта: после его
        ужесточения непрофильные чаты (напр. «Балашиха Трефилов Вывоз») продолжали
        получать заявки. Перепроверяем ТОЛЬКО авто-импортированные строки
        (account_id задан) — группы, заведённые вручную/из конфига, не трогаем:
        у них служебные названия, и фильтр по имени к ним неприменим.
        Возвращает названия выключенных групп."""
        from app.engine import group_filter
        cats = await self._load_cat_refs(tenant_id)
        turned_off: list[str] = []
        async with get_session() as s:
            groups = await repo.list_groups(s, tenant_id, platform)
            for g in groups:
                if g.disabled or g.account_id is None or not (g.title or "").strip():
                    continue
                # РУЧНАЯ РАЗМЕТКА НЕПРИКОСНОВЕННА. Владелец указал роль чата в
                # «Кому что слать» — фильтр по названию тут не судья. Без этой
                # проверки строка 'g.is_blacklist = g.is_crew = g.is_free_tech =
                # False' ниже сбрасывала бы выбор человека при каждой суточной
                # перепроверке, и внутренний чат машинистов снова получал бы
                # заявки на технику — ровно то, от чего кнопка и защищает.
                if getattr(g, "role_locked", False):
                    continue
                # УЖЕ классифицированную группу (своя категория ИЛИ отдельный пул —
                # crew/blacklist/free/universal) заново дропать НЕЛЬЗЯ: правила
                # ужесточаются со временем (просьба 04.08 — строгий drop по
                # умолчанию для нового), а ключевые слова не обязаны покрывать
                # КАЖДЫЙ вариант написания (эмодзи-разделители, падежи). Инцидент:
                # ужесточение молча отключило уже вручную/ранее верно
                # классифицированные группы, у которых название не идеально легло
                # под новые ключевые слова. drop применяем ТОЛЬКО к тем, кто и так
                # ещё ничем не размечен.
                already_classified = (g.category_id is not None or g.is_universal
                                      or g.is_crew or g.is_blacklist or g.is_free_tech)
                verdict = group_filter.classify_name(g.title, cats)
                if verdict == "drop":
                    if already_classified:
                        continue
                    g.disabled = True
                    turned_off.append(g.title)
                    continue
                # ЧС-чат — отдельный пул: только сообщения с тегом #чс.
                if verdict == "blacklist":
                    g.is_blacklist = True
                    g.is_universal = g.is_crew = g.is_free_tech = False
                    continue
                if verdict == "crew":
                    # чат экипажа/машинистов: заявки на технику туда НЕ шлём
                    g.is_crew = True
                    g.is_blacklist = g.is_universal = g.is_free_tech = False
                    continue
                if verdict == "free":
                    # «Свободная техника»: только #свободно, обычная заявка НЕ идёт
                    # (просьба 04.08 — раньше «свободн» тонуло в общем пуле).
                    g.is_free_tech = True
                    g.is_blacklist = g.is_universal = g.is_crew = False
                    continue
                g.is_blacklist = g.is_crew = g.is_free_tech = False
                # ВСЕ типы техники из названия — и для уже импортированных чатов
                # тоже, иначе 115 «многотиповых» чатов так и остались бы с одной
                # категорией до тех пор, пока их кто-нибудь не переимпортирует.
                all_cats = group_filter.name_categories(g.title, cats)
                if all_cats:
                    if g.category_id is None:
                        g.category_id = all_cats[0]
                    # Главную категорию не переигрываем (её мог задать человек),
                    # а вот доп. типы держим в актуальном состоянии по названию.
                    g.extra_cats = repo._dump_extra(all_cats, g.category_id)
                elif isinstance(verdict, int) and g.category_id is None:
                    g.category_id = verdict     # заодно уточняем категорию
                # «Спецтехника …» — получает КАЖДУЮ заявку. Только чаты БЕЗ своего
                # профиля: назвал тип техники — получает заявки по нему и ничего
                # сверх (требование владельца 11.08).
                g.is_universal = group_filter.is_universal_name(
                    (g.title or "").lower(), has_profile=g.category_id is not None)
        if turned_off:
            log.info("tenant %s: перепроверка фильтром выключила %d непрофильных: %s",
                     tenant_id, len(turned_off), turned_off)
        return turned_off

    def mark_fresh_login(self, account_id: int) -> None:
        """Кабинет сообщает: этот аккаунт человек ТОЛЬКО ЧТО подключил вручную.
        Вызывать ДО start_tenant — auto_import_on_connect прочитает пометку и
        отчитается о готовности групп, как после настоящего подключения."""
        self._fresh_logins.add(int(account_id))

    async def auto_import_on_connect(self, tenant_id: int, platform: Platform,
                                     account_id: int, fresh: bool = False):
        """АВТОМАТ: при подключении аккаунта сам выгрузить и разложить его группы —
        без ручной кнопки. Список чатов у любой платформы может догружаться после
        коннекта не мгновенно (WhatsApp — известно и давно, groupFetchAllParticipating
        сразу после connect отдаёт 0/503; 15.08 обнаружилось то же и у Telegram —
        свежий аккаунт сразу после привязки на реальной заявке отдал «подходящих
        чатов не нашлось», хотя группы у него были: гонка между стартом воркера и
        прогревом dialog-листа Telethon). Поэтому догоняем повторами на ВСЕХ трёх
        платформах, не только у WhatsApp — просто с разной настойчивостью: у
        WhatsApp список неполный ощутимо дольше, у Telegram/MAX обычно хватает
        короткого догона. Импорт идемпотентен (уже добавленные пропускаются).

        fresh=True — только что залогинились (собираем всегда); иначе (рестарт) собираем
        лишь если у аккаунта ещё нет групп в БД (иначе уже собрано ранее)."""
        # Telegram зовёт этот метод НЕ напрямую после логина, а через start_tenant →
        # _start_tenant_tg, куда fresh не прокидывается. Поэтому кабинет помечает
        # аккаунт «только что вошёл» отдельно (mark_fresh_login) — иначе настоящее
        # подключение Telegram неотличимо от рядового рестарта процесса, и человек
        # либо не получал бы ответа вовсе, либо получал бы его на каждом рестарте.
        if int(account_id) in self._fresh_logins:
            fresh = True
        self._fresh_logins.discard(int(account_id))
        try:
            if not fresh:
                async with get_session() as s:
                    have = any(g.account_id == account_id
                               for g in await repo.list_groups(s, tenant_id, platform))
                if have:
                    return  # уже собран ранее — не дёргаем сеть на каждом рестарте
                # АККАУНТ С НУЛЁМ ГРУПП: без этой проверки предыдущая («have») не
                # спасает — heartbeat_loop поднимает каналы заново каждые 5 минут
                # (self-healing), и КАЖДЫЙ такой рестарт заново запускал бы весь
                # догон (до 2 мин у Telegram/MAX, до 27 у WhatsApp) и слал бы
                # владельцу «не нашлось» СНОВА, вечно, для аккаунта, у которого
                # групп реально нет. Прогоняем полностью ОДИН раз за жизнь
                # процесса; настоящий повторный вход (fresh=True) обходит этот
                # гард намеренно — человек только что сам нажал «подключить».
                if (tenant_id, platform, account_id) in self._autoimport_done:
                    return
            # Гард НА АККАУНТ, а не на (тенант, платформа): раньше подключение второго
            # номера того же канала попадало на активный подбор первого и молча
            # выходило — группы второго аккаунта не подтягивались вообще.
            key = (tenant_id, platform, account_id)
            if key in self._autoimport_running:
                return
            self._autoimport_running.add(key)
            try:
                st = await self.import_groups(tenant_id, platform)  # смарт по умолчанию, по всем акк.
                # заодно перепроверяем ранее добавленных: фильтр мог стать строже
                await self.recheck_groups(tenant_id, platform)
                # и сразу считаем историю — рейтинг живых групп должен работать с первого дня
                self._spawn(self.bootstrap_activity(tenant_id, platform))
                log.info("tenant %s: АВТО-подбор %s при подключении — +%d (по категориям %d, "
                         "общих %d), личных отсеяно %d", tenant_id, platform.value,
                         st["added"], st["spec"], st["common"], st["dropped"])
                # WhatsApp синхронизируется долго и может переподключаться — добираем
                # настойчиво ~27 мин. Telegram/MAX обычно готовы за один заход, но
                # короткий безопасный догон (~2 мин) закрывает гонку старта и не
                # тратит впустую время, если список и так уже полный.
                whatsapp = platform == Platform.whatsapp
                retries, interval = (18, 90) if whatsapp else (6, 20)
                quiet = 0
                for _ in range(retries):
                    await asyncio.sleep(interval)
                    st = await self.import_groups(tenant_id, platform)
                    if st["added"]:
                        quiet = 0
                        log.info("tenant %s: %s авто-добор +%d (догрузились имена групп)",
                                 tenant_id, platform.value, st["added"])
                    elif st.get("listed", 0) > 0:
                        # СПИСОК ПРИШЁЛ (мессенджер отдал чаты), новых нет — считаем
                        # стабилизировавшимся. Признак именно listed, а не checked:
                        # checked считает лишь ЕЩЁ НЕ СОХРАНЁННЫЕ чаты и со второго
                        # прохода почти всегда 0, из-за чего выход не срабатывал и
                        # догон крутился полный срок (27 минут у WhatsApp).
                        quiet += 1
                        if quiet >= 2:
                            break
            finally:
                self._autoimport_running.discard(key)
            self._autoimport_done.add((tenant_id, platform, account_id))
            # ГОТОВО. Раньше владелец узнавал об этом только из сообщения при
            # подключении («уже подтягиваются») — а оно уходило РАНЬШЕ, чем
            # реально успевал завершиться импорт, и клиент видел «подходящих
            # чатов не нашлось» на первой же тестовой заявке (разбор 15.08).
            # Теперь отдельное сообщение шлётся именно по факту завершения.
            await self._notify_groups_ready(tenant_id, platform, account_id, fresh=fresh)
        except Exception as e:
            log.warning("tenant %s: авто-подбор %s не удался: %s", tenant_id, platform.value, e)

    async def _notify_groups_ready(self, tenant_id: int, platform: Platform,
                                   account_id: int, fresh: bool = False) -> None:
        """Честно сообщить владельцу, что распределение групп ЭТОГО аккаунта
        закончилось — с реальными цифрами, а не абстрактным «всё готово»."""
        titles = {Platform.whatsapp: "WhatsApp", Platform.telegram: "Telegram",
                 Platform.max: "MAX"}
        try:
            async with get_session() as s:
                groups = [g for g in await repo.list_groups(s, tenant_id, platform)
                         if g.account_id == account_id]
            if not groups:
                # «Не нашлось» — ответ на ДЕЙСТВИЕ человека, а не новость сама по
                # себе. На рядовом рестарте процесса (fresh=False) молчим: аккаунт
                # с нулём групп иначе слал бы это владельцу после каждого
                # перезапуска — а их бывает по несколько за день.
                if not fresh:
                    log.info("tenant %s: %s acc=%s — групп нет, владельцу не пишу "
                             "(не было подключения, обычный старт)",
                             tenant_id, platform.value, account_id)
                    return
                text = (f"🔍 {titles.get(platform, platform.value)}: распределение групп "
                        f"завершено, но подходящих чатов не нашлось. Если группы точно "
                        f"есть — «📇 Группы и категории» → «🔍 Проверить и поправить "
                        f"получателей», бот подберёт их сам.")
            else:
                profile = sum(1 for g in groups if repo.group_cat_ids(g))
                common = len(groups) - profile
                text = (f"✅ {titles.get(platform, platform.value)}: группы разложены — "
                        f"{len(groups)} всего ({profile} профильных, {common} общих). "
                        f"Можно рассылать.")
            await self._dm_owner(tenant_id, text)
        except Exception as e:
            log.warning("tenant %s: не удалось отчитаться о готовности групп %s: %s",
                        tenant_id, platform.value, e)

    async def unlink_account(self, account_id: int) -> dict:
        """Отключить аккаунт НАСОВСЕМ: для WhatsApp — не просто заглушить воркер, а
        снять привязанное устройство на стороне WhatsApp, потом остановить.

        Разбор 06.08: раньше удаление/перенос аккаунта делали stop_account + удаление
        строки в БД. Устройство «Google Chrome (Ubuntu)» при этом навсегда оставалось
        в списке связанных на телефоне владельца. Лимит устройств у WhatsApp (обычно
        4) выедался призраками, WhatsApp вышибал живые сессии (401), код просил
        переподвязку — и каждая переподвязка слала владельцу пуш «Синхронизация ...
        завершена». Возвращает результат отвязки, чтобы вызывающий мог честно сказать
        пользователю, снялось устройство или его придётся убрать руками."""
        async with get_session() as s:
            acc = await s.get(Account, account_id)
            platform = acc.platform if acc else None
        res: dict = {"ok": True, "logged_out": False}
        if platform == Platform.whatsapp:
            try:
                res = await wa_adapter.unlink(account_id)
            except Exception as e:
                log.warning("WA acc=%s отвязка не удалась: %s", account_id, e)
                res = {"ok": False, "logged_out": False, "error": str(e)}
            if res.get("logged_out"):
                log.info("WA acc=%s: устройство снято на стороне WhatsApp", account_id)
            else:
                log.warning("WA acc=%s: на сервере отвязать не вышло (%s) — устройство "
                            "останется в списке на телефоне", account_id, res.get("error") or "сокет мёртв")
        await self.stop_account(account_id)
        return res

    async def stop_account(self, account_id: int):
        self._acc_tenant.pop(account_id, None)
        w = self._tg_workers.pop(account_id, None)
        if w:
            await w.stop()
        m = self._max_workers.pop(account_id, None) or self._max_logins.pop(account_id, None)
        if m:
            await m.stop()
        wa = self._wa_workers.pop(account_id, None)
        if wa:
            await wa.stop()

    async def shutdown(self, drain_timeout: float = 90):
        """Остановка движка. Сначала ДОЖИДАЕМСЯ идущих рассылок (до drain_timeout),
        иначе заявка обрывалась на середине: часть партнёров её получала, часть нет,
        а после рестарта дедуп считал заявку уже разосланной — остаток терялся."""
        pending = [t for t in list(self._bg_tasks) if not t.done()]
        if pending:
            log.info("shutdown: дожидаюсь %d незавершённых рассылок (до %.0fс)",
                     len(pending), drain_timeout)
            done, still = await asyncio.wait(pending, timeout=drain_timeout)
            if still:
                log.warning("shutdown: %d рассылок не успели — отменяю", len(still))
                for t in still:
                    t.cancel()
                await asyncio.gather(*still, return_exceptions=True)
        # остановить фон активности и НЕ потерять несброшенные счётчики
        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
        if self._activity_task and not self._activity_task.done():
            self._activity_task.cancel()
            try:
                await self._activity_task
            except (asyncio.CancelledError, Exception):
                pass
        await self._flush_activity()
        for aid in list(self._tg_workers.keys()) + list(self._max_workers.keys()) + list(self._wa_workers.keys()):
            await self.stop_account(aid)
        # WhatsApp-воркер СОЗНАТЕЛЬНО НЕ ОСТАНАВЛИВАЕМ (разбор 07.08).
        #
        # Раньше здесь стоял wa_adapter.WORKER.stop(), и каждый перезапуск движка рвал
        # разом ВСЕ живые WhatsApp-сессии. По логу: 46 перезапусков воркера за неделю
        # при 140 подключениях всего — то есть БОЛЬШЕ ПОЛОВИНЫ всех переподключений
        # порождали мы сами, а не сеть и не WhatsApp. Для WhatsApp частые переподключения
        # с одного номера выглядят как автоматизированная активность и заканчиваются
        # разлогином (код 401), после чего клиенту нужно заново привязывать номер.
        #
        # Node-процесс переживает смерть Python: при следующем старте ensure() видит
        # живой /health и ПЕРЕИСПОЛЬЗУЕТ его вместе со всеми поднятыми сессиями —
        # перезапуск движка перестаёт быть событием для WhatsApp вообще.
        #
        # Обновление кода воркера при этом не теряется: ensure() сверяет отпечаток
        # worker.js и, если он изменился, просит воркер завершиться (POST /shutdown)
        # и поднимает новый. То есть сессии рвутся ТОЛЬКО когда правился сам воркер.
        log.info("WhatsApp-воркер оставлен работать — сессии переживут перезапуск движка")


ENGINE = EngineManager()
