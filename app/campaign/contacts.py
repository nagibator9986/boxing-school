"""Карточка возврата: сегмент, статус, сверка с базой бота и отметка исхода.

Список берётся из разбора старых переписок WhatsApp (Excel, 21.10.2026): этап общения,
итог, препятствие. Писать можно далеко не всем из него — 141 из 212 сначала проверяет
человек: был ли ребёнок на пробном, оплатил ли счёт. Иначе бот предложил бы пробное
тому, кто уже занимается.

Правило всего модуля: решения только **в сторону осторожности**. Сверка с ботом может
отложить или исключить контакт, но никогда не делает «можно писать» сама — это решает
человек отметкой исхода или чистый разбор («интерес затих», проверка не нужна). Первое
сообщение уходит только после одобрения человеком (:func:`send_check` — последняя
проверка перед ним), дальше статус ведёт переписка (:func:`progress`).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Final

__all__ = [
    "RECENT_DAYS",
    "BotFacts",
    "CampaignOutcome",
    "CampaignResult",
    "CampaignSegment",
    "CampaignStatus",
    "Decision",
    "IN_PLAY",
    "MANUAL_STARTABLE",
    "Progress",
    "apply_outcome",
    "apply_result",
    "auto_decision",
    "initial_decision",
    "next_touch_at",
    "progress",
    "reconcile",
    "segment_for",
    "send_check",
]


class CampaignStatus(str, Enum):
    """Где контакт в работе.

    Путь: проверка → можно писать → черновик (пишет бот) → одобрен (человеком) →
    отправлено → ответил → записался → купил. Первое сообщение может написать и
    администратор сама, с номера бота: тогда сразу «отправлено». Молчит после сообщения
    и напоминания — «касания»: бот пишет снова через месяц, три и полгода (сроки —
    ``policies.campaign.winback_days``). Туда же попадает и тот, кто не ответил на дожим
    бота. В сторону: отказ, не ответил (касания кончились), стоп, не доставлено, не пишем.
    """

    NEEDS_CHECK = "needs_check"
    READY = "ready"
    DRAFT = "draft"
    APPROVED = "approved"
    SENT = "sent"
    REPLIED = "replied"
    BOOKED = "booked"
    BOUGHT = "bought"
    DECLINED = "declined"
    NO_ANSWER = "no_answer"
    OPTED_OUT = "opted_out"
    UNDELIVERED = "undelivered"
    EXCLUDED = "excluded"
    #: Молчит — ждёт следующего касания (через месяц, три, полгода).
    WINBACK = "winback"


class CampaignSegment(str, Enum):
    """О чём контакту писать — от этого зависит первое сообщение."""

    FADED = "faded"                    # интерес затих до записи
    NO_REPLY = "no_reply"              # школа не ответила на его вопрос
    BOOKED_UNKNOWN = "booked_unknown"  # записан, дошёл ли — неизвестно
    AFTER_TRIAL = "after_trial"        # был на пробном, купил ли — неизвестно
    NO_SHOW = "no_show"                # записан, но не пришёл (после проверки)
    INVOICE = "invoice"                # просил счёт, оплата неизвестна
    LATER = "later"                    # просил написать позже
    FORMER = "former"                  # занимался раньше
    LIVE = "live"                      # разговор идёт прямо сейчас
    OTHER_PROGRAM = "other_program"    # спрашивал не про бокс и кикбоксинг
    CURRENT_CLIENT = "current_client"  # уже занимается
    REFUSED = "refused"                # отказался
    NOT_CLIENT = "not_client"          # не клиентский диалог
    UNCLEAR = "unclear"                # разбор не понял переписку: голосовые, вложения
    UNKNOWN = "unknown"                # этап, которого разбор не знал
    AFTER_NUDGES = "after_nudges"      # писал боту и не ответил ни на один шаг дожима


class CampaignOutcome(str, Enum):
    """Что выяснил человек, проверяя контакт."""

    BOUGHT = "bought"          # купил абонемент / занимается
    CAME = "came"              # был на пробном, не купил
    NO_SHOW = "no_show"        # на пробное не пришёл
    WRITE = "write"            # писать можно, как есть
    LATER = "later"            # написать позже, с даты
    REFUSED = "refused"        # отказался
    NOT_CLIENT = "not_client"  # сотрудник, служебный или чужой номер
    #: Не человек, а данные: статус проставлен по разбору и базе бота (:func:`auto_decision`).
    AUTO = "auto"
    #: «Не писать» из списка: решение человека, повторная загрузка файла его не отменяет.
    STOP = "stop"


class CampaignResult(str, Enum):
    """Чем кончилось, по отметке человека — уже после сообщения."""

    BOOKED = "booked"      # записался на пробное
    BOUGHT = "bought"      # купил абонемент — это и есть продажа
    DECLINED = "declined"  # отказался


#: После этих статусов контакт ведёт отправка или он закрыт: сверка и импорт их не трогают.
_SETTLED: Final[frozenset[CampaignStatus]] = frozenset(
    {
        CampaignStatus.SENT,
        CampaignStatus.REPLIED,
        CampaignStatus.BOOKED,
        CampaignStatus.BOUGHT,
        CampaignStatus.DECLINED,
        CampaignStatus.NO_ANSWER,
        CampaignStatus.OPTED_OUT,
        CampaignStatus.UNDELIVERED,
        CampaignStatus.EXCLUDED,
        CampaignStatus.WINBACK,
    }
)

#: Сообщение ушло, а разговор ещё может сдвинуть статус: ответ, запись, покупка, стоп.
#: «Не ответил» — тоже: родитель, ответивший через две недели, ответил на рассылку.
IN_PLAY: Final[frozenset[CampaignStatus]] = frozenset(
    {
        CampaignStatus.SENT,
        CampaignStatus.REPLIED,
        CampaignStatus.BOOKED,
        CampaignStatus.NO_ANSWER,
        CampaignStatus.WINBACK,
    }
)

#: Откуда человек может отметить итог: и после тишины, и после недоставки — он мог
#: дозвониться сам.
_RESULT_FROM: Final[frozenset[CampaignStatus]] = frozenset(
    {
        CampaignStatus.SENT,
        CampaignStatus.REPLIED,
        CampaignStatus.BOOKED,
        CampaignStatus.BOUGHT,
        CampaignStatus.DECLINED,
        CampaignStatus.NO_ANSWER,
        CampaignStatus.UNDELIVERED,
        CampaignStatus.WINBACK,
    }
)

#: Откуда первое сообщение администратора с номера бота начинает круг возврата, а не
#: значит «человек вошёл в разговор» (владелец, 26.11.2026): клиенту ещё не писали,
#: писали и он молчит, или сообщение не дошло. Ответил, записался, купил, отказался,
#: «не пишем», стоп — там её сообщение значит то же, что и раньше.
MANUAL_STARTABLE: Final[frozenset[CampaignStatus]] = frozenset(
    {
        CampaignStatus.NEEDS_CHECK,
        CampaignStatus.READY,
        CampaignStatus.DRAFT,
        CampaignStatus.APPROVED,
        CampaignStatus.UNDELIVERED,
        CampaignStatus.SENT,
        CampaignStatus.NO_ANSWER,
        CampaignStatus.WINBACK,
    }
)

#: Статусы «писать можно или почти можно» — их сверка с ботом возвращает на проверку.
_WRITABLE: Final[frozenset[CampaignStatus]] = frozenset(
    {CampaignStatus.READY, CampaignStatus.DRAFT, CampaignStatus.APPROVED}
)

#: Сколько дней после последней переписки с ботом диалог считается свежим: такой клиент
#: и так в разговоре, и «вы интересовались у нас…» ему писать нельзя.
RECENT_DAYS: Final[int] = 7

#: Этапы из Excel разбора (колонка «Этап и статус») → сегмент.
_STAGE_SEGMENTS: Final[dict[str, CampaignSegment]] = {
    "интерес затих до записи": CampaignSegment.FADED,
    "записан - исход пробного неизвестен": CampaignSegment.BOOKED_UNKNOWN,
    "после пробного / бесплатного курса": CampaignSegment.AFTER_TRIAL,
    "запросил счет - оплата неизвестна": CampaignSegment.INVOICE,
    "просил вернуться позже": CampaignSegment.LATER,
    "бывший посетитель - возможен возврат": CampaignSegment.FORMER,
    "текущий диалог": CampaignSegment.LIVE,
    "другие занятия - проверить предложение": CampaignSegment.OTHER_PROGRAM,
    # Листы «Все контакты» и «Проверить контекст» того же файла.
    "действующий клиент / сообщил об оплате": CampaignSegment.CURRENT_CLIENT,
    "отказ / предложение не подходит": CampaignSegment.REFUSED,
    "не клиентский диалог": CampaignSegment.NOT_CLIENT,
    # Лист «Проверить контекст»: разбор не смог прочитать переписку.
    "не хватает контекста": CampaignSegment.UNCLEAR,
}

#: Сегменты, которым не пишем вовсе, и почему.
_CLOSED_SEGMENTS: Final[dict[CampaignSegment, str]] = {
    CampaignSegment.LIVE: "Разговор идёт сейчас — его продолжает администратор",
    CampaignSegment.OTHER_PROGRAM: "Спрашивал о другой программе — это вопрос администратору",
    CampaignSegment.CURRENT_CLIENT: "Уже занимается",
    CampaignSegment.REFUSED: "Отказался",
    CampaignSegment.NOT_CLIENT: "Не клиентский диалог",
}

#: Школа сама не ответила на вопрос — такому клиенту сначала извинение (колонка
#: «Статус первого анализа»: «Компания не вернулась к запросу»).
_NO_REPLY_RE: Final[re.Pattern[str]] = re.compile(r"не вернулась к запросу|не ответил[аи]? клиенту", re.I)


def _stage_key(text: str | None) -> str:
    value = (text or "").lower().replace("ё", "е")
    value = re.sub(r"[—–‒-]", "-", value)
    value = re.sub(r"\s*-\s*", " - ", value)
    return re.sub(r"\s+", " ", value).strip()


def segment_for(stage: str | None, first_status: str | None = None) -> CampaignSegment:
    """Сегмент по этапу из разбора. Незнакомый этап — ``UNKNOWN``: его проверит человек."""
    segment = _STAGE_SEGMENTS.get(_stage_key(stage), CampaignSegment.UNKNOWN)
    if segment is CampaignSegment.FADED and _NO_REPLY_RE.search(first_status or ""):
        return CampaignSegment.NO_REPLY
    return segment


@dataclass(frozen=True, slots=True)
class Decision:
    """Новое состояние контакта и причина — её видит администратор."""

    status: CampaignStatus
    segment: CampaignSegment
    reason: str | None = None


def initial_decision(segment: CampaignSegment, *, check_required: bool) -> Decision:
    """Статус свежего контакта из разбора.

    Сразу «можно писать» — только «интерес затих» без пометки «нужна проверка»: про
    остальных неизвестно главное — занимается ли ребёнок уже.
    """
    if segment in _CLOSED_SEGMENTS:
        return Decision(CampaignStatus.EXCLUDED, segment, _CLOSED_SEGMENTS[segment])
    if segment is CampaignSegment.UNCLEAR:
        return Decision(
            CampaignStatus.NEEDS_CHECK,
            segment,
            "Разбор не понял переписку (голосовые, вложения, звонки) — посмотрите чат и решите сами",
        )
    if segment in (CampaignSegment.FADED, CampaignSegment.NO_REPLY) and not check_required:
        return Decision(CampaignStatus.READY, segment)
    return Decision(CampaignStatus.NEEDS_CHECK, segment)


@dataclass(frozen=True, slots=True)
class BotFacts:
    """Что знает о номере сам бот: его база видит то, чего не видел разбор Excel."""

    conversation_id: str | None = None
    #: Последнее сообщение в диалоге — от клиента или от бота (напоминание тоже считается).
    last_activity_at: datetime | None = None
    #: Последнее сообщение самого клиента.
    last_inbound_at: datetime | None = None
    stop_word: bool = False
    lead_status: str | None = None
    trial_at: datetime | None = None
    human_pause: bool = False
    ignored: bool = False


def reconcile(
    status: CampaignStatus,
    segment: CampaignSegment,
    facts: BotFacts,
    *,
    now: datetime,
    checked_at: datetime | None,
    recent_days: int = RECENT_DAYS,
) -> Decision | None:
    """Сверка с базой бота. ``None`` — менять нечего.

    ``checked_at`` — когда исход отметил человек. Мягкие сигналы (свежий диалог, пауза
    человека, прошедшая запись) он уже видел, если переписка с ботом была до отметки, и
    решение человека они не отменяют. Переписка после отметки — новость: клиент снова
    говорит с ботом, и написать ему «вы интересовались у нас…» посреди разговора нельзя.
    Жёсткие запреты (сотрудник, стоп-слово, купил, пробное впереди) действуют всегда.
    """
    if status in _SETTLED:
        return None
    if facts.ignored:
        return Decision(CampaignStatus.EXCLUDED, segment, "Номер в списке исключений бота: сотрудник или рабочий чат")
    if facts.stop_word:
        return Decision(CampaignStatus.OPTED_OUT, segment, "Писал боту стоп-слово — больше не пишем")
    if facts.lead_status == "converted":
        return Decision(CampaignStatus.EXCLUDED, segment, "По заявке в боте — купил абонемент")
    if facts.lead_status == "trial_booked" and facts.trial_at is not None and facts.trial_at > now:
        # Не исключение навсегда: после пробного контакт снова нужен — пришёл ли, купил ли.
        return Decision(
            CampaignStatus.NEEDS_CHECK,
            CampaignSegment.BOOKED_UNKNOWN,
            f"Записан ботом на пробное {_local_day(facts.trial_at)} — после него проверить, пришёл ли",
        )
    if status not in (_WRITABLE | {CampaignStatus.NEEDS_CHECK}):
        return None
    # Новость — только то, что написал сам клиент: напоминание бота после отметки ничего не меняет.
    after_check = (
        checked_at is not None and facts.last_inbound_at is not None and facts.last_inbound_at > checked_at
    )
    if checked_at is not None and not after_check:
        return None
    if facts.lead_status == "trial_booked" and facts.trial_at is not None:
        return Decision(
            CampaignStatus.NEEDS_CHECK,
            CampaignSegment.BOOKED_UNKNOWN,
            f"Записан ботом на пробное {_local_day(facts.trial_at)} — проверить, пришёл ли",
        )
    if facts.human_pause:
        return Decision(CampaignStatus.NEEDS_CHECK, segment, "В диалоге с ботом отвечает администратор")
    if facts.last_activity_at is not None and now - facts.last_activity_at < timedelta(days=recent_days):
        return Decision(
            CampaignStatus.NEEDS_CHECK,
            segment,
            f"Переписывался с ботом {_local_day(facts.last_activity_at)} — диалог свежий",
        )
    if after_check:
        # Клиент писал боту уже после отметки: того, что человек проверял, может уже не быть.
        return Decision(
            CampaignStatus.NEEDS_CHECK,
            segment,
            f"Писал боту {_local_day(facts.last_inbound_at)}, уже после проверки — проверить заново",
        )
    return None


#: «Сообщил об оплате» в колонке «Оплата по переписке» — единственное, что разбор знает об
#: оплате наверняка. «Оплата неизвестна», «не оплатил» — не оплата.
_PAID_RE: Final[re.Pattern[str]] = re.compile(
    r"сообщил[аи]? об оплате|оплатил[аи]?\b|оплата (?:прошла|поступила|подтвержден)|оплачено", re.I
)
_NOT_PAID_RE: Final[re.Pattern[str]] = re.compile(r"неизвестн|не оплатил|не оплачен|не подтвержд", re.I)

#: Что пишется в статусе контакта, проставленном по данным, — так его читает администратор.
_AUTO_REASONS: Final[dict[CampaignSegment, str]] = {
    CampaignSegment.AFTER_TRIAL: "Был на пробном; оплатил ли — неизвестно",
    CampaignSegment.BOOKED_UNKNOWN: "Записывался на пробное; дошёл ли — неизвестно",
    CampaignSegment.NO_SHOW: "Записывался, но отменил или не пришёл",
    CampaignSegment.INVOICE: "Просил счёт; оплата неизвестна",
    CampaignSegment.LATER: "Просил написать позже",
    CampaignSegment.FORMER: "Занимался раньше",
    CampaignSegment.FADED: "Интерес затих до записи",
    CampaignSegment.NO_REPLY: "Школа не ответила на его вопрос",
}


def auto_decision(
    segment: CampaignSegment,
    facts: BotFacts,
    *,
    trial_info: str | None,
    payment_info: str | None,
    now: datetime,
    recent_days: int = RECENT_DAYS,
) -> Decision:
    """Статус по данным разбора и базы бота — без проверки человеком (владелец, 30.11.2026).

    «Проверить исход» по одному номеру — это часы работы, а разбор и бот уже знают почти
    всё, что можно знать. Оплату разбор не знает почти ни у кого («Неизвестно»), поэтому
    оплативший — только тот, кто «сообщил об оплате», и тот, кого бот записал как купившего.
    Остальным статус ставится по пробному («есть текст о посещении», «записан, исход
    неизвестен», «отмена»), а первое сообщение сегмента написано так, чтобы не обидеть и
    того, кто уже занимается («Как ему понравилось?», «Получилось прийти?»).

    Запреты базы бота — те же, что в сверке, и сильнее данных: стоп-слово, сотрудник, пробное
    впереди, администратор в диалоге, свежая переписка с ботом. ``NEEDS_CHECK`` — пока не
    писать (причина в ``reason``); как она пройдёт, следующий проход поставит статус сам.
    """
    if facts.ignored:
        return Decision(CampaignStatus.EXCLUDED, segment, "Номер в списке исключений бота: сотрудник или рабочий чат")
    if facts.stop_word:
        return Decision(CampaignStatus.OPTED_OUT, segment, "Писал боту стоп-слово — больше не пишем")
    if facts.lead_status == "converted":
        return Decision(CampaignStatus.EXCLUDED, segment, "По заявке в боте — купил абонемент")
    payment = payment_info or ""
    if _PAID_RE.search(payment) and not _NOT_PAID_RE.search(payment):
        return Decision(CampaignStatus.EXCLUDED, segment, "По переписке сообщил об оплате — уже занимается")
    if segment in _CLOSED_SEGMENTS:
        return Decision(CampaignStatus.EXCLUDED, segment, _CLOSED_SEGMENTS[segment])
    if facts.lead_status == "trial_booked" and facts.trial_at is not None:
        day = _local_day(facts.trial_at)
        if facts.trial_at > now:
            return Decision(
                CampaignStatus.NEEDS_CHECK, CampaignSegment.BOOKED_UNKNOWN,
                f"Записан ботом на пробное {day} — напишем после него",
            )
        return Decision(
            CampaignStatus.READY, CampaignSegment.BOOKED_UNKNOWN,
            f"Записан ботом на пробное {day}; дошёл ли — неизвестно",
        )
    if facts.human_pause:
        return Decision(CampaignStatus.NEEDS_CHECK, segment, "В диалоге с ботом сейчас отвечает администратор")
    if facts.last_activity_at is not None and now - facts.last_activity_at < timedelta(days=recent_days):
        return Decision(
            CampaignStatus.NEEDS_CHECK, segment,
            f"Переписывался с ботом {_local_day(facts.last_activity_at)} — разговор свежий, ведёт бот",
        )
    if segment in (CampaignSegment.UNCLEAR, CampaignSegment.UNKNOWN):
        return Decision(
            CampaignStatus.NEEDS_CHECK, segment,
            "Разбор не понял переписку (голосовые, вложения) — посмотрите чат и отметьте исход",
        )
    trial = (trial_info or "").lower().replace("ё", "е")
    refined = segment
    if segment is not CampaignSegment.INVOICE:
        if "отмен" in trial or "неявк" in trial:
            refined = CampaignSegment.NO_SHOW
        elif "посещени" in trial:
            refined = CampaignSegment.AFTER_TRIAL
        elif "записан" in trial:
            refined = CampaignSegment.BOOKED_UNKNOWN
    return Decision(CampaignStatus.READY, refined, _AUTO_REASONS.get(refined, "Статус по данным разбора"))


def apply_outcome(
    outcome: CampaignOutcome, segment: CampaignSegment, *, not_before: datetime | None = None
) -> Decision:
    """Что делать с контактом после проверки человеком."""
    if outcome is CampaignOutcome.BOUGHT:
        return Decision(CampaignStatus.EXCLUDED, segment, "Купил абонемент / занимается")
    if outcome is CampaignOutcome.REFUSED:
        return Decision(CampaignStatus.EXCLUDED, segment, "Отказался")
    if outcome is CampaignOutcome.NOT_CLIENT:
        return Decision(CampaignStatus.EXCLUDED, segment, "Не клиент: сотрудник, служебный или чужой номер")
    if outcome is CampaignOutcome.CAME:
        return Decision(CampaignStatus.READY, CampaignSegment.AFTER_TRIAL, "Был на пробном, абонемент не купил")
    if outcome is CampaignOutcome.NO_SHOW:
        return Decision(CampaignStatus.READY, CampaignSegment.NO_SHOW, "Записывался, но на пробное не пришёл")
    if outcome is CampaignOutcome.LATER:
        if not_before is None:
            raise ValueError("для «позже» нужна дата")
        return Decision(CampaignStatus.READY, segment, f"Написать не раньше {_local_day(not_before)}")
    return Decision(CampaignStatus.READY, segment, "Проверено: писать можно")


def send_check(
    status: CampaignStatus,
    segment: CampaignSegment,
    facts: BotFacts,
    *,
    now: datetime,
    checked_at: datetime | None,
    approved_at: datetime | None,
    recent_days: int = RECENT_DAYS,
) -> Decision | None:
    """Последняя сверка перед первым сообщением. ``None`` — отправлять можно.

    Между одобрением черновика и отправкой проходят часы и дни: клиент мог за это время
    записаться сам, написать «стоп» или заговорить с администратором. Здесь те же правила,
    что и в сверке CRM, и ещё два, важных именно в момент отправки: администратор
    отвечает в диалоге прямо сейчас — и клиент писал боту уже после одобрения (тогда
    черновик «вы интересовались у нас…» мог устареть).
    """
    decision = reconcile(status, segment, facts, now=now, checked_at=checked_at, recent_days=recent_days)
    if decision is not None:
        return decision
    if facts.human_pause:
        return Decision(CampaignStatus.NEEDS_CHECK, segment, "В диалоге с ботом сейчас отвечает администратор")
    if approved_at is not None and facts.last_inbound_at is not None and facts.last_inbound_at > approved_at:
        return Decision(
            CampaignStatus.NEEDS_CHECK,
            segment,
            f"Писал боту {_local_day(facts.last_inbound_at)}, уже после одобрения — черновик мог устареть",
        )
    return None


@dataclass(frozen=True, slots=True)
class Progress:
    """Что сделать с контактом, которому уже написали."""

    decision: Decision | None = None
    #: Пора одно напоминание: клиент молчит, первое сообщение доставлено.
    remind: bool = False
    #: Когда клиент ответил впервые после сообщения — для воронки.
    replied_at: datetime | None = None
    #: Контакт уходит в касания: с этого момента считаются сроки (последнее наше
    #: сообщение без ответа).
    winback_since: datetime | None = None


def next_touch_at(since: datetime | None, step: int | None, days: Sequence[float]) -> datetime | None:
    """Когда следующее касание. ``None`` — касаний не осталось (или отсчёт не начат).

    Сроки считаются от одной точки — последнего нашего сообщения без ответа, — а не от
    прошлого касания: «через месяц, через три месяца и через полгода» владелец назвал
    от того момента, как клиент замолчал (26.11.2026).
    """
    done = int(step or 0)
    if since is None or done < 0 or done >= len(days):
        return None
    return since + timedelta(days=float(days[done]))


def progress(
    status: CampaignStatus,
    segment: CampaignSegment,
    facts: BotFacts,
    *,
    now: datetime,
    sent_at: datetime | None,
    reminder_sent_at: datetime | None,
    delivered: bool,
    undelivered: str | None,
    remind_after: timedelta,
    give_up_after: timedelta,
    winback_days: Sequence[float] = (),
    winback_since: datetime | None = None,
    winback_step: int | None = None,
    winback_last_at: datetime | None = None,
    touch_undelivered: str | None = None,
) -> Progress:
    """Статус после сообщения — по переписке, которую дальше ведёт сам бот.

    Ответ клиента, запись и покупку видно в базе бота, отдельной отметки они не ждут.
    Запись засчитывается, только если пробное позже сообщения: старая запись, о которой
    человек знал, проверяя контакт, — не результат рассылки. Покупка до сообщения
    сюда не доходит: такой контакт сверка исключила бы ещё до отправки.

    Молчание после сообщения и напоминания — не конец: контакт уходит в касания
    (``winback_days`` — через сколько дней от последнего нашего сообщения писать снова).
    Касания кончились, а клиент так и не ответил, — «не ответил». Пустой ``winback_days``
    — касаний нет, как было до 26.11.2026.
    """
    if status not in IN_PLAY:
        return Progress()
    # С какого момента ждём ответа: первое сообщение — или вход в касания.
    anchor = winback_since if status is CampaignStatus.WINBACK else sent_at
    if anchor is None:
        return Progress()
    inbound = facts.last_inbound_at
    replied_at = inbound if inbound is not None and inbound > anchor else None
    if facts.stop_word:
        return Progress(Decision(CampaignStatus.OPTED_OUT, segment, "Попросил больше не писать"), replied_at=replied_at)
    if facts.lead_status == "converted":
        return Progress(Decision(CampaignStatus.BOUGHT, segment, "Купил абонемент — отметка в боте"), replied_at=replied_at)
    if status is CampaignStatus.BOOKED:
        return Progress(replied_at=replied_at)
    if facts.lead_status == "trial_booked" and facts.trial_at is not None and facts.trial_at > anchor:
        return Progress(
            Decision(CampaignStatus.BOOKED, segment, f"Записался на пробное {_local_day(facts.trial_at)}"),
            replied_at=replied_at,
        )
    if status is CampaignStatus.REPLIED:
        return Progress()
    if replied_at is not None:
        done = int(winback_step or 0) if status is CampaignStatus.WINBACK else 0
        reason = f"Ответил после касания {done} — разговор ведёт бот" if done else "Ответил — разговор ведёт бот"
        return Progress(Decision(CampaignStatus.REPLIED, segment, reason), replied_at=replied_at)
    if status is CampaignStatus.WINBACK:
        if facts.lead_status == "not_target":
            return Progress(Decision(CampaignStatus.EXCLUDED, segment, "По заявке в боте — не целевой, касаний не будет"))
        if touch_undelivered:
            return Progress(Decision(CampaignStatus.UNDELIVERED, segment, touch_undelivered))
        if next_touch_at(winback_since, winback_step, winback_days) is not None:
            return Progress()
        last = winback_last_at or winback_since
        if winback_since is not None and last is not None and now - last >= give_up_after:
            return Progress(Decision(CampaignStatus.NO_ANSWER, segment, "Не ответил ни на одно касание"))
        return Progress()
    if status is CampaignStatus.NO_ANSWER:
        if winback_step is None and winback_days:
            # «Не ответил» до касаний (рассылка до 26.11.2026): отсчёт — от последнего
            # нашего сообщения, напоминания или первого.
            return _to_winback(segment, reminder_sent_at or sent_at, winback_days)
        return Progress()
    if undelivered:
        return Progress(Decision(CampaignStatus.UNDELIVERED, segment, undelivered))
    if reminder_sent_at is None:
        if now - sent_at >= remind_after + give_up_after:
            # Напоминание так и не ушло (рассылку выключали, бот молчал): спустя такой срок
            # «напомню о себе» читалось бы как новая рассылка, а не как одно напоминание.
            return _give_up(segment, sent_at, winback_days, "Не ответил на сообщение")
        return Progress(remind=delivered and now - sent_at >= remind_after)
    if now - reminder_sent_at >= give_up_after:
        return _give_up(segment, reminder_sent_at, winback_days, "Не ответил ни на сообщение, ни на напоминание")
    return Progress()


def _give_up(segment: CampaignSegment, since: datetime, days: Sequence[float], reason: str) -> Progress:
    """Молчит после сообщения и напоминания: касания, если они есть, иначе «не ответил»."""
    if days:
        return _to_winback(segment, since, days)
    return Progress(Decision(CampaignStatus.NO_ANSWER, segment, reason))


def _to_winback(segment: CampaignSegment, since: datetime, days: Sequence[float]) -> Progress:
    first = next_touch_at(since, 0, days)
    when = f" — первое касание {_local_day(first)}" if first is not None else ""
    return Progress(
        Decision(CampaignStatus.WINBACK, segment, f"Не ответил{when}"),
        winback_since=since,
    )


def apply_result(result: CampaignResult, status: CampaignStatus, segment: CampaignSegment) -> Decision | None:
    """Итог, отмеченный человеком после сообщения. ``None`` — из этого статуса нельзя."""
    if status not in _RESULT_FROM:
        return None
    if result is CampaignResult.BOOKED:
        return Decision(CampaignStatus.BOOKED, segment, "Записался — отметка администратора")
    if result is CampaignResult.BOUGHT:
        return Decision(CampaignStatus.BOUGHT, segment, "Купил абонемент — отметка администратора")
    return Decision(CampaignStatus.DECLINED, segment, "Отказался — отметка администратора")


def _local_day(value: datetime) -> str:
    """Дата по часам школы — так её читает администратор."""
    from zoneinfo import ZoneInfo

    from app.config import get_settings

    try:
        zone = ZoneInfo(get_settings().timezone)
    except Exception:  # noqa: BLE001 - кривое имя зоны не повод падать
        zone = ZoneInfo("Asia/Almaty")
    return value.astimezone(zone).strftime("%d.%m")
