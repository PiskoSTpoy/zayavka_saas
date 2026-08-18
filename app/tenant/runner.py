# -*- coding: utf-8 -*-
"""
Runner клиентских ботов: держит МНОГО ботов в одном процессе (по одному на
контору). Каждый бот поллит независимо; какой тенант он обслуживает — прокинуто
в хендлеры как workflow-переменная tenant_id.

Так реализуется «свой бот у каждого клиента» без отдельного процесса на каждого:
один backend, N ботов. Масштабируется до десятков контор на одном сервере.
"""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties

from app import repo
from app.db import get_session
from app.tenant.client_bot import build_client_router

log = logging.getLogger("runner")

# @username главного бота — подставляем в ответ постороннему, чтобы он понял,
# куда идти за своим кабинетом. Заполняется в run.py при старте.
MAIN_BOT_USERNAME = ""


class TenantRunner:
    def __init__(self):
        self._bots: dict[int, tuple[Bot, asyncio.Task]] = {}
        # Единый бот на все конторы (см. attach_uni_bot). None — не поднят,
        # тогда всё работает ровно как раньше: каждой конторе свой бот.
        self._uni_bot = None

    def is_bot_live(self, tenant_id: int) -> bool:
        """Кабинет реально поллит: зарегистрирован и его задача-поллер ещё жива.
        По этому флагу `_provision` не рапортует «Готово» раньше времени, а
        самолечение видит упавшего бота и поднимает заново."""
        pair = self._bots.get(tenant_id)
        if not pair:
            return False
        task = pair[1]
        return not task.done()

    async def start_tenant_bot(self, tenant_id: int, token: str) -> bool:
        """Поднять бота конторы. Идемпотентно: если уже запущен — не дублируем."""
        if self.is_bot_live(tenant_id):
            return True
        # Реестр помнит тенанта, но задача-поллер умерла (сеть/Telegram) — вычищаем
        # труп, иначе `if tenant_id in self._bots` вечно врал бы «живой» и кабинет
        # не поднялся бы уже никогда до полного рестарта процесса.
        self._bots.pop(tenant_id, None)
        try:
            # Кто владелец кабинета — только он имеет право им управлять.
            async with get_session() as s:
                t = await repo.get_tenant(s, tenant_id)
                owner_id = int(t.owner_tg_id) if t and t.owner_tg_id else 0
            if not owner_id:
                log.error("тенант %s без owner_tg_id — бот НЕ поднят (иначе кабинет "
                          "был бы открыт любому)", tenant_id)
                return False

            bot = Bot(token, default=DefaultBotProperties(parse_mode="HTML"))
            # Живость токена проверяем СРАЗУ, до старта поллинга: битый/отозванный
            # токен раньше молча уходил в фон, а клиент получал «Готово» и мёртвый бот.
            #
            # 🔴 НО: «токен не принят» и «нет интернета» — РАЗНЫЕ вещи. Раньше любая
            # ошибка тут считалась битым токеном, и при обрыве связи в момент старта
            # кабинет НЕ поднимался вообще — бот «лежал» до ручного вмешательства
            # (реальный сбой 01.08: ClientConnectorError → «кабинет не поднят»).
            # Теперь не пускаем ТОЛЬКО при явном отказе авторизации; при сетевой
            # ошибке стартуем — polling сам переподключится, когда сеть вернётся.
            from aiogram.exceptions import TelegramUnauthorizedError
            try:
                await bot.get_me()
            except TelegramUnauthorizedError as e:
                log.error("тенант %s: токен ОТОЗВАН или неверен (%s) — кабинет не поднят",
                          tenant_id, e)
                try:
                    await bot.session.close()
                except Exception:
                    pass
                return False
            except Exception as e:
                log.warning("тенант %s: проверка токена не удалась (%s) — похоже, нет "
                            "связи с Telegram. Поднимаю кабинет всё равно: polling "
                            "подключится сам, когда сеть вернётся.", tenant_id, e)
            dp = Dispatcher()
            dp["tenant_id"] = tenant_id  # прокидываем в каждый хендлер
            dp["owner_tg_id"] = owner_id

            # Движок пишет людям ПРЯМО В БОТ (отчёты о доставке, предупреждения).
            # Отдельного «чата отчётов» в этом продукте нет — всё приходит сюда.
            async def _dm(tg_id: int, text: str):
                await bot.send_message(tg_id, text)

            try:
                from app.engine.manager import ENGINE as _ENG
                _ENG.register_dm(tenant_id, _dm)
            except Exception as e:
                log.warning("тенант %s: не удалось подключить отправку в бот: %s", tenant_id, e)

            replied: dict = {}   # кому уже объяснили (чтобы не спамить в ответ)

            async def _only_team(handler, event, data):
                """ЗАЩИТА ДОСТУПА: кабинет обслуживает ВЛАДЕЛЬЦА и его КОМАНДУ.
                Один клиент оплатил доступ и может пригласить сотрудников через
                deep-link — приглашённые попадают в TenantMember и получают такой
                же доступ к кабинету (только «управление командой» остаётся
                привилегией владельца, это уже проверяет обработчик экрана).

                Постороннему (не в команде) отвечаем один раз в час, а не молчим:
                тишина выглядит как поломка, а не как «вы не в этой команде».
                """
                from app import config as _cfg
                if _cfg.OPEN_ACCESS:  # тестовый режим: кабинет открыт всем
                    return await handler(event, data)
                u = data.get("event_from_user")
                uid = int(getattr(u, "id", 0) or 0)
                txt = ""
                if hasattr(event, "text") and isinstance(event.text, str):
                    txt = event.text.strip()
                # deep-link приглашения: пусть /start team_TOKEN долетит до хендлера —
                # там приглашённого пропишем в команду.
                #
                # Проверка ровно та же, что в самом хендлере (client_bot.start:
                # `invite_arg.startswith("team_")`). Раньше здесь стояло
                # `"team_" in txt` — подстрока ГДЕ УГОДНО, и посторонний, приславший
                # «/start Xteam_», проходил гейт закрытого кабинета: хендлер такой
                # аргумент за приглашение не считал, но приветствие с НАЗВАНИЕМ
                # КОНТОРЫ и меню уже показывал. Рассинхрон двух проверок — типовой
                # способ обойти защиту доступа.
                is_start_invite = txt.startswith("/start team_")
                # АДМИН сервиса имеет доступ ко ВСЕМ кабинетам (поддержка/владелец сети).
                is_admin = uid in _cfg.ADMIN_TG_IDS
                # ТЕКУЩИЙ владелец — ИЗ БД на каждый запрос, а НЕ closure-переменная
                # owner_id (та захвачена ОДИН РАЗ при старте бота). Просьба 04.08
                # «передать права владельца»: без этого бывший владелец сохранял бы
                # is_owner=True, а новый не получал его до перезапуска процесса —
                # передача молча не работала бы в уже поднятом кабинете.
                cur_owner_id = owner_id
                try:
                    async with get_session() as s:
                        _t = await repo.get_tenant(s, tenant_id)
                        if _t and _t.owner_tg_id:
                            cur_owner_id = int(_t.owner_tg_id)
                except Exception as _e:
                    log.warning("не удалось проверить текущего владельца: %s", _e)
                allowed = uid == cur_owner_id or is_admin or is_start_invite
                if not allowed:
                    try:
                        async with get_session() as s:
                            allowed = await repo.is_team_member(s, tenant_id, uid)
                    except Exception as _e:
                        log.warning("не удалось проверить членство: %s", _e)
                if not allowed:
                    log.warning("тенант %s: доступ отклонён для tg_id=%s", tenant_id, uid or None)
                    import time as _t
                    if uid and _t.time() - replied.get(uid, 0) > 3600:
                        replied[uid] = _t.time()
                        where = (f"\n\nСвою компанию подключить — @{MAIN_BOT_USERNAME}"
                                 if MAIN_BOT_USERNAME else "")
                        text = ("🔒 Это закрытый кабинет компании. Доступ — только по "
                                "ссылке-приглашению от владельца. Попросите у него ссылку "
                                "и откройте бота по ней." + where)
                        try:
                            if hasattr(event, "answer") and hasattr(event, "message"):
                                await event.answer()                    # callback
                                await event.message.answer(text)
                            elif hasattr(event, "answer"):
                                await event.answer(text)                # message
                        except Exception:
                            pass
                    return None
                data["is_owner"] = (uid == cur_owner_id or is_admin)
                # Кладём тот же признак в контекст запроса: главное меню строится
                # из 40+ мест, и передать аргумент в каждое нереально. Без этого
                # владелец после почти любого действия получал меню сотрудника
                # (без «Команды» и «Статистики», зато с бесполезным «Выйти из
                # команды») — меню прыгало между двумя видами.
                from app.tenant.client_bot import set_request_owner
                set_request_owner(data["is_owner"])
                return await handler(event, data)

            dp.message.middleware(_only_team)
            dp.callback_query.middleware(_only_team)
            # Свежий роутер на КАЖДОГО тенанта: общий нельзя (aiogram запрещает
            # подключать один Router к нескольким Dispatcher — из-за этого
            # раньше поднимался только первый кабинет-бот).
            dp.include_router(build_client_router())
            task = asyncio.create_task(
                dp.start_polling(bot, handle_signals=False),
                name=f"client_bot_{tenant_id}",
            )

            def _died(t: asyncio.Task, tid: int = tenant_id):
                """Поллинг кабинета умер — раньше это никто не замечал, и кабинет
                оставался мёртвым до перезапуска процесса. Логируем и снимаем из
                реестра, чтобы самопроверка движка подняла его заново."""
                if t.cancelled():
                    return
                exc = t.exception()
                self._bots.pop(tid, None)
                if exc is not None:
                    log.error("Клиентский бот тенанта %s УПАЛ: %s", tid, exc)
                else:
                    log.warning("Клиентский бот тенанта %s остановился", tid)

            task.add_done_callback(_died)
            self._bots[tenant_id] = (bot, task)
            log.info("Клиентский бот тенанта %s запущен", tenant_id)
            return True
        except Exception as e:
            log.exception("Не удалось запустить бота тенанта %s: %s", tenant_id, e)
            return False

    def attach_uni_bot(self, bot) -> None:
        """Подключить ЕДИНОГО бота — он обслуживает конторы, у которых своего
        кабинет-бота нет. Подключается один раз при старте, и с этого момента
        любая выборка «каким ботом писать этой конторе» имеет запасной ответ.
        """
        self._uni_bot = bot
        try:
            from app.engine.manager import ENGINE as _ENG

            async def _uni_dm(tg_id: int, text: str):
                await bot.send_message(tg_id, text)

            _ENG.set_uni_sender(_uni_dm)
        except Exception as e:
            log.warning("единый бот: не удалось подключить отправку движка: %s", e)

    def _bot_for(self, tenant_id: int):
        """Каким ботом писать этой конторе. Свой кабинет-бот приоритетнее — пока
        легаси-кабинеты живы, их сообщения должны идти из них же, чтобы человек
        не получал одну переписку в двух разных ботах."""
        pair = self._bots.get(tenant_id)
        if pair:
            return pair[0]
        return self._uni_bot

    async def send_to_tenant_owner(self, tenant_id: int, text: str) -> bool:
        """Отправить сообщение ВЛАДЕЛЬЦУ тенанта его же кабинет-ботом (например
        суточную сводку заявок). True — ушло."""
        bot = self._bot_for(tenant_id)
        if bot is None:
            return False
        async with get_session() as s:
            t = await repo.get_tenant(s, tenant_id)
            owner = int(t.owner_tg_id) if t and t.owner_tg_id else 0
        if not owner:
            return False
        try:
            await bot.send_message(owner, text)
            return True
        except Exception as e:
            log.warning("не удалось отправить владельцу тенанта %s: %s", tenant_id, e)
            return False

    async def send_document_to_owner(self, tenant_id: int, data: bytes, filename: str,
                                     caption: str = "", markup=None) -> bool:
        """Отправить владельцу ФАЙЛ его же кабинет-ботом (суточная выгрузка
        контактов). Фолбэк на случай, когда витрина-бот не поднята: без него
        дайджест просто некуда было бы доставить."""
        bot = self._bot_for(tenant_id)
        if bot is None:
            return False
        async with get_session() as s:
            t = await repo.get_tenant(s, tenant_id)
            owner = int(t.owner_tg_id) if t and t.owner_tg_id else 0
        if not owner:
            return False
        try:
            from aiogram.types import BufferedInputFile
            await bot.send_document(owner, BufferedInputFile(data, filename),
                                    caption=caption, reply_markup=markup)
            return True
        except Exception as e:
            log.warning("не удалось отправить файл владельцу тенанта %s: %s", tenant_id, e)
            return False

    async def stop_tenant_bot(self, tenant_id: int) -> None:
        pair = self._bots.pop(tenant_id, None)
        if not pair:
            return
        bot, task = pair
        task.cancel()
        try:
            await bot.session.close()
        except Exception:
            pass

    async def start_all(self) -> int:
        """Поднять всех тенантов, у кого уже есть клиентский бот (после рестарта)."""
        async with get_session() as s:
            tenants = await repo.all_tenants_with_bot(s)
            started = 0
            for t in tenants:
                # Битый/несовместимый токен (напр. сменился SAAS_SECRET_KEY) не должен
                # ронять старт ВСЕХ контор — пропускаем только пострадавшую.
                try:
                    token = await repo.get_client_bot_token(s, t.id)
                except Exception as e:
                    log.error("тенант %s: не удалось расшифровать токен бота (%s). "
                              "Проверьте SAAS_SECRET_KEY — кабинет не поднят.", t.id, e)
                    continue
                if token and await self.start_tenant_bot(t.id, token):
                    started += 1
        log.info("Поднято клиентских ботов: %s", started)
        return started

    async def shutdown(self) -> None:
        for tid in list(self._bots.keys()):
            await self.stop_tenant_bot(tid)


# Глобальный синглтон — им пользуется и registrar (после создания бота), и run.py.
RUNNER = TenantRunner()
