"""
ai_analyze.py — разбор сообщений диспетчерского чата через Claude (Anthropic API).

Что определяет по тексту одного сообщения:
  • реальная это заявка на технику или просто болтовня/сводка;
  • тип техники (даже если ключевого слова нет в явном виде);
  • поля заявки: дата, адрес, телефон, ответственный;
  • похоже ли сообщение на ответ менеджера («взял», «выехал», «нет машин», цена и т.п.).

Модель: claude-haiku-4-5 — самая дешёвая, выбрана пользователем.
Системный промпт кэшируется (prompt caching). На таком объёме затраты — копейки.

ВАЖНО: нужен отдельный ключ ANTHROPIC_API_KEY с console.anthropic.com
(оплата по токенам). Это НЕ подписка Max — её сюда подключить нельзя.
"""
from __future__ import annotations

import os
from typing import Literal, Optional

import anthropic
from pydantic import BaseModel

MODEL = "claude-haiku-4-5"  # явный выбор пользователя (дешевле всего)

# Типы техники — синхронизированы с routes в config.json
EquipmentType = Literal[
    "самосвал",
    "автовышка",
    "манипулятор",
    "погрузчик",
    "автокран",
    "экскаватор",
    "длинномер",
    "трал",
    "другое",
]

MessageKind = Literal[
    "новая_заявка",     # клиент/диспетчер просит технику
    "ответ_менеджера",  # менеджер реагирует на заявку
    "болтовня",         # не относится к заявкам
    "сводка",           # дневной отчёт (Всего/Закрыто нами/Не закрыто ...)
    "другое",
]

SYSTEM_PROMPT = """Ты — ассистент диспетчерской службы аренды спецтехники.
Тебе дают ОДНО сообщение из рабочего чата (Telegram/MAX). Сообщения на русском,
часто с сокращениями, опечатками, голосовой расшифровкой. Твоя задача — разобрать
сообщение и заполнить структуру строго по схеме. Ничего не выдумывай: если поля нет
в тексте — ставь null.

ЧТО СЧИТАТЬ ЗАЯВКОЙ (is_request = true):
Просьба предоставить/прислать технику на объект: есть тип техники и/или дата, адрес,
объём работ, телефон ответственного. Пример: «04.06 к 9:00 самосвал, перевозка трубы,
Сигнальный проезд 13Б, Аксёнов +7 965 122-03-61».

ЧТО НЕ ЗАЯВКА (is_request = false):
- Болтовня, приветствия, обсуждения, благодарности → message_kind = "болтовня".
- Дневные сводки/отчёты с фразами «Всего», «Закрыто нами», «Закрыто заказчиком»,
  «Не закрыто», «Заявок от ...» → message_kind = "сводка".
- Ответ менеджера на заявку → message_kind = "ответ_менеджера" (см. ниже).

ОТВЕТ МЕНЕДЖЕРА (is_manager_reply = true, message_kind = "ответ_менеджера"):
Сообщение, в котором кто-то реагирует на заявку: «взял», «беру», «в работе»,
«сделаю», «выехал», «отправил машину», «принял», «ок», «нашёл», «будет к 9»,
а также отказ/проблема: «нет машин», «занят», «не успеваю», «нет водителя»,
или называет цену/ставку. Это НЕ новая заявка.

ТИП ТЕХНИКИ (equipment_type) — распознавай по смыслу и синонимам:
- самосвал
- автовышка: «автовышка», «вышка», «АГП», «люлька»
- манипулятор: «манипулятор», «КМУ», «маник», «кран-борт»
- погрузчик: «погрузчик», «фронтальный», «фронтал», «телескоп»
- автокран: «автокран», «кран» (если на авто), «ивановец», тоннаж «25т кран»
- экскаватор: «экскаватор», «экскаватор-погрузчик», «ЭП», «JCB», «гусеничный»
- длинномер: «длинномер», «шаланда», «20 тонник» для перевозки
- трал: «трал», «низкорамник»
- «другое»: техника есть, но тип не из списка.
- null: техники в сообщении нет.

ПОЛЯ ЗАЯВКИ (если есть в тексте, иначе null):
- date: дата и/или время подачи как в тексте («04.06.2026 к 09:00», «08.06-12.06 к 8:00»).
- address: адрес/точка («Сигнальный проезд 13Б», «с. Новохаритоново, д. 203/1»).
- phone: телефон ответственного.
- responsible: ФИО/имя ответственного («Аксёнов Дмитрий», «Сергей Свинарёв»).

summary: одна короткая строка по-русски, суть сообщения (до 100 символов).
confidence: насколько ты уверен в is_request — "high" / "medium" / "low".
"""


class Analysis(BaseModel):
    """Результат разбора одного сообщения."""
    is_request: bool
    confidence: Literal["high", "medium", "low"]
    message_kind: MessageKind
    is_manager_reply: bool
    equipment_type: Optional[EquipmentType] = None
    date: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = None
    responsible: Optional[str] = None
    summary: str


class AnalysisError(RuntimeError):
    """Не удалось получить разбор от модели."""


_client: anthropic.Anthropic | None = None


def _get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise AnalysisError(
                "Не задан ANTHROPIC_API_KEY. Возьми ключ на console.anthropic.com "
                "(оплата по токенам) и положи в переменную окружения."
            )
        # max_retries: SDK сам ретраит 429/5xx с бэк-оффом
        _client = anthropic.Anthropic(max_retries=3)
    return _client


def analyze(text: str, sender: str | None = None) -> Analysis:
    """Разобрать одно сообщение. Бросает AnalysisError при сбое API."""
    if not text or not text.strip():
        raise AnalysisError("Пустое сообщение")

    user_block = text if sender is None else f"Отправитель: {sender}\nСообщение:\n{text}"

    try:
        response = _get_client().messages.parse(
            model=MODEL,
            max_tokens=512,
            # Системный промпт кэшируется. Примечание: для Haiku минимальный
            # кэшируемый префикс ~4096 токенов — если промпт короче, кэш просто
            # не включится (без ошибки), но на таком объёме это не критично.
            system=[
                {
                    "type": "text",
                    "text": SYSTEM_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=[{"role": "user", "content": user_block}],
            output_format=Analysis,
        )
    except anthropic.APIError as e:
        raise AnalysisError(f"Ошибка Anthropic API: {e}") from e

    if response.parsed_output is None:
        raise AnalysisError(f"Модель не вернула валидный JSON (stop={response.stop_reason})")
    return response.parsed_output


def safe_analyze(text: str, sender: str | None = None) -> Analysis | None:
    """Как analyze(), но при сбое возвращает None (для graceful fallback в боте)."""
    try:
        return analyze(text, sender)
    except AnalysisError:
        return None


if __name__ == "__main__":
    # Простой тест: python ai_analyze.py
    samples = [
        "04.06.2026 к 09:00 длинномер с кониками, перевозка трубы 225м, "
        "точка погрузки Сигнальный проезд 13Б, Аксёнов Дмитрий +7 965 122-03-61",
        "На 03.06.2026 Заявок от энергетиков: Всего 4, Закрыто нами 1, Не закрыто 2",
        "взял в работу, машина будет к 8",
        "ребята всем доброе утро )",
        "нужен экскаватор-погрузчик завтра на Алтуфьевское ш. 28к1",
    ]
    for s in samples:
        a = analyze(s)
        print("—", s[:55])
        print(f"   request={a.is_request} kind={a.message_kind} "
              f"тех={a.equipment_type} ответ_менеджера={a.is_manager_reply} "
              f"conf={a.confidence}")
        if a.is_request:
            print(f"   дата={a.date} адрес={a.address} тел={a.phone} отв={a.responsible}")
