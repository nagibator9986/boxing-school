"""Чат, пришедший с рекламы, обязан получать ответ.

02.09.2026 клиент пришёл по объявлению в Instagram, написал «хочу записать
ребёнка на пробную тренировку» и «13 лет девочка» — и не получил ничего.
Причина: WhatsApp Business сам отправляет автоприветствие, оно возвращается к
нам эхом, которого нет в нашем outbox, и бот принимал его за живого оператора.
Дальше он ставил себе паузу на два часа и молчал на всё, что писал человек.

Здесь проверяется и починка, и то, что она не отменила защиту «бот не пишет
поверх человека»: после первой реплики клиента эхо снова означает оператора.
"""

from __future__ import annotations

from typing import Sequence

import pytest

from app.core.pipeline import PipelineDeps, process_inbound
from app.kb import loader as kb_loader
from app.llm.client import FakeLLMClient, FakeTurn
from app.types import PipelineDecision

from tests.conftest import RecordingQueue, webhook_payload

CHAT_ID = "77776171888"

#: Текст, который WhatsApp Business подставляет в чат из рекламы.
AD_GREETING = "ЖМИ ОТПРАВИТЬ!"


@pytest.fixture
async def llm() -> FakeLLMClient:
    return FakeLLMClient([])


@pytest.fixture
def clock(monkeypatch):
    """Часы конвейера: ``clock.at(секунды)`` — момент следующего вебхука."""
    from datetime import datetime, timedelta, timezone

    from app.core import pipeline

    start = datetime.now(tz=timezone.utc)

    class Clock:
        def at(self, seconds: float) -> None:
            moment = start + timedelta(seconds=seconds)
            monkeypatch.setattr(pipeline, "_utcnow", lambda: moment)

    return Clock()


@pytest.fixture
async def deps(kb, state, sessionmaker, settings, llm) -> PipelineDeps:
    kb_loader.swap(kb)
    return PipelineDeps(
        sessionmaker=sessionmaker,
        state=state,
        llm=llm,
        kb=kb_loader.get_snapshot,
        queue=RecordingQueue(),
        settings=settings,
    )


async def client_says(deps, llm, message_id: str, text: str, answer: str = "Хорошо."):
    """Реплика клиента; модель отвечает по скрипту."""
    llm.reset([FakeTurn.answer(answer)])
    return await process_inbound(deps, webhook_payload(message_id, text, chat_id=CHAT_ID))


async def echo(deps, message_id: str, text: str):
    """Исходящее, которого нет в нашем outbox: автоприветствие или человек."""
    return await process_inbound(
        deps, webhook_payload(message_id, text, chat_id=CHAT_ID, is_echo=True)
    )


def actions(decisions: Sequence[PipelineDecision]) -> list[str]:
    return [d.action.value for d in decisions]


def replies(decisions: Sequence[PipelineDecision]) -> str:
    return "\n".join(out.text or "" for d in decisions for out in d.outbound)


# --------------------------------------------------------------------------- #
# Реклама
# --------------------------------------------------------------------------- #
async def test_ad_greeting_does_not_silence_the_bot(deps, llm) -> None:
    """Автоприветствие рекламы приходит раньше клиента — перехватывать некого."""
    first = await echo(deps, "ad-echo", AD_GREETING)
    assert [d.reason for d in first] == ["auto_reply"]

    answer = await client_says(
        deps,
        llm,
        "ad-1",
        "Здравствуйте, хочу записать ребенка на пробную тренировку!",
        answer="Здравствуйте! Запишем. В каком районе удобно заниматься?",
    )

    assert actions(answer) == ["reply"]
    assert "Запишем" in replies(answer)


async def test_second_client_message_after_ad_is_answered_too(deps, llm) -> None:
    """Клиент дописывает возраст — бот отвечает, а не молчит два часа."""
    await echo(deps, "ad-echo-2", AD_GREETING)
    await client_says(deps, llm, "ad-2", "Хочу записать ребёнка")

    answer = await client_says(deps, llm, "ad-3", "13 лет девочка", answer="Отлично, подходит.")

    assert actions(answer) == ["reply"]


# --------------------------------------------------------------------------- #
# Защита «бот не пишет поверх человека» — на месте
# --------------------------------------------------------------------------- #
async def test_operator_after_the_client_still_silences_the_bot(deps, llm) -> None:
    """Как только клиент написал, эхо снова означает живого человека в диалоге.

    Это главная страховка владельца: «если я уже отвечаю клиенту, чтобы бот не
    писал параллельно». Починка рекламы не имеет права её ослабить.
    """
    await client_says(deps, llm, "op-1", "Здравствуйте")

    entered = await echo(deps, "op-echo", "Добрый день, это администратор школы")
    assert [d.reason for d in entered] == ["operator_entered"]

    after = await client_says(deps, llm, "op-2", "А сколько стоит?")
    assert actions(after) == ["silent"]


async def test_human_writing_first_silences_the_bot(deps, llm, clock) -> None:
    """Человек написал из аккаунта первым — бот молчит с этой секунды.

    Сначала правило звучало как «любое исходящее до первой реплики клиента —
    автоприветствие». Владелец показал, чем это плохо: он писал клиенту сам, а
    бот продолжал вмешиваться в разговор. Теперь признака два — текст
    автоприветствия и молчание клиента, — и одного «клиент не писал» мало.

    Клиент отвечает человеку не в ту же секунду: ответ в ту же секунду с 07.12
    означает автоприветствие рекламы (см. тесты ниже), поэтому здесь — через полминуты.
    """
    clock.at(0)
    entered = await echo(deps, "manual-echo", "Здравствуйте, это школа бокса, пишет Азамат")
    assert [d.reason for d in entered] == ["operator_entered"]

    clock.at(30)
    after = await client_says(deps, llm, "manual-1", "Здравствуйте", answer="Здравствуйте!")

    assert actions(after) == ["silent"], "бот заговорил поверх человека"


async def test_unknown_outgoing_text_is_not_taken_for_the_ad_greeting(deps, llm) -> None:
    """Совпадение ищется по настроенному тексту, а не по «первое исходящее»."""
    entered = await echo(deps, "manual-echo-2", "Добрый день! Отправляю вам расписание")

    assert [d.reason for d in entered] == ["operator_entered"]


async def test_auto_reply_in_the_middle_of_a_talk_does_not_silence_the_bot(deps, llm) -> None:
    """Автоответ WhatsApp приходит и посреди разговора — это не человек.

    Живая переписка 03.09.2026: клиент спросил про расписание, ему ушло
    «Hello! Thank you for contacting us. We'll get back to you soon.» — и бот
    замолчал навсегда. Дальше всю переписку вёл человек, а на вопрос об оплате
    клиент ждал ответа тридцать семь минут.

    Раньше признаком автоматики было «клиент ещё ни разу не писал». Здесь
    клиент уже написал — и признак не сработал.
    """
    await client_says(deps, llm, "mid-1", "Здравствуйте")

    auto = await echo(deps, "mid-2", "Hello! Thank you for contacting us. We'll get back to you soon.")
    assert [d.reason for d in auto] == ["auto_reply"]

    after = await client_says(
        deps, llm, "mid-3", "Можно график расписания?", answer="Конечно, подскажу."
    )

    assert actions(after) == ["reply"], "бот замолчал из-за автоответа WhatsApp"


# --------------------------------------------------------------------------- #
# Приветствие с упоминанием рекламы
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "text",
    [
        "Здравствуйте, увидела рекламу",
        "Здравствуйте! По объявлению",
        "Привет, я по рекламе",
        "Здравствуйте, нашла вас в инстаграме",
        "Здравствуйте, увидел вашу рекламу",
    ],
)
def test_ad_opener_still_gets_the_menu(text: str) -> None:
    """«Здравствуйте, увидела рекламу» — это приветствие, а не вопрос.

    Клиент с таргета ничего не спросил, и меню из четырёх пунктов нужно ему так
    же, как поздоровавшемуся молча. Без этого модель сочиняла собственное меню —
    с другими пунктами и на двух языках сразу.
    """
    from app.core.pipeline import _is_bare_greeting

    assert _is_bare_greeting(text)


@pytest.mark.parametrize(
    "text",
    [
        "Здравствуйте, увидела рекламу, сколько стоит абонемент?",
        "Здравствуйте! По объявлению. Ребёнку 7 лет, куда подойти?",
        "Здравствуйте, хочу записать ребёнка",
    ],
)
def test_question_after_the_ad_mention_is_answered_not_menued(text: str) -> None:
    """Спросил — получает ответ на вопрос, а не список пунктов."""
    from app.core.pipeline import _is_bare_greeting

    assert not _is_bare_greeting(text)


async def test_changed_ad_greeting_with_the_school_name_does_not_silence_the_bot(deps, llm) -> None:
    """11.09.2026: приветствие рекламы сменилось, список в CRM остался старым.

    Бот принял «Рады приветствовать вас в Ainazarov Top Team!» за человека и молчал
    на «Хочу записать ребёнка на бесплатную пробную тренировку».
    """
    greeting = (
        "Здравствуйте! 🥊 Рады приветствовать вас в Ainazarov Top Team!\n"
        "Набираем детей от 5 лет на бокс и кикбоксинг.\nПервая тренировка — бесплатно 🙌"
    )
    first = await echo(deps, "ad-new-echo", greeting)
    assert [d.reason for d in first] == ["auto_reply"]

    answer = await client_says(
        deps, llm, "ad-new-1", "Здравствуйте! Хочу записать ребёнка на бесплатную пробную тренировку.",
        answer="Здравствуйте! Подскажите, сколько лет ребёнку?",
    )
    assert actions(answer) == ["reply"]


async def test_school_name_outside_a_greeting_is_still_a_human(deps, llm) -> None:
    """Название школы в рабочем сообщении — не приветствие: человек в диалоге."""
    entered = await echo(deps, "brand-echo", "Отправляю расписание Ainazarov Top Team на неделю")

    assert [d.reason for d in entered] == ["operator_entered"]


# --------------------------------------------------------------------------- #
# Приветствие, которого нет в списке CRM, — по времени (07.12.2026)
# --------------------------------------------------------------------------- #
#: Приветствие рекламы, которого нет ни в списке CRM, ни с названием школы.
UNKNOWN_GREETING = "Добрый день! 👋 Спасибо за интерес к нашим тренировкам. Чем можем помочь?"




async def test_unrecognised_ad_greeting_with_the_client_in_the_same_second_lets_the_bot_answer(
    deps, llm, clock
) -> None:
    """С 04.12 бот молчал в каждой новой заявке с рекламы: приветствие сменилось.

    Приветствие и первое сообщение клиента WhatsApp присылает разом — человек так
    быстро не пишет. Эхо само по себе ещё похоже на человека, но сообщение клиента
    в ту же секунду выдаёт автоматику: бот снимает паузу и отвечает.
    """
    clock.at(0)
    first = await echo(deps, "unk-echo", UNKNOWN_GREETING)
    assert [d.reason for d in first] == ["operator_entered"]

    clock.at(1)
    answer = await client_says(
        deps, llm, "unk-1", "Здравствуйте! Хочу на бесплатное пробное",
        answer="Здравствуйте! Сколько лет ребёнку?",
    )
    assert actions(answer) == ["reply"], "бот промолчал в новой заявке с рекламы"

    clock.at(60)
    more = await client_says(deps, llm, "unk-2", "8 лет", answer="Подходит.")
    assert actions(more) == ["reply"]


async def test_client_answering_the_human_a_minute_later_keeps_the_bot_silent(deps, llm, clock) -> None:
    """Человек написал первым, клиент ответил через минуту — разговор ведёт человек."""
    clock.at(0)
    await echo(deps, "late-echo", "Здравствуйте, это школа бокса, пишет администратор")

    clock.at(60)
    after = await client_says(deps, llm, "late-1", "Здравствуйте")

    assert actions(after) == ["silent"]


async def test_window_edge_ten_seconds(deps, llm, clock) -> None:
    """Граница окна: десять секунд — ещё автоматика, одиннадцать — уже человек."""
    from app.core import auto_greeting

    assert auto_greeting.WINDOW.total_seconds() == 10

    clock.at(0)
    await echo(deps, "edge-echo", UNKNOWN_GREETING)
    clock.at(10)
    inside = await client_says(deps, llm, "edge-1", "Здравствуйте", answer="Здравствуйте!")
    assert actions(inside) == ["reply"]


async def test_eleven_seconds_is_a_human(deps, llm, clock) -> None:
    clock.at(0)
    await echo(deps, "edge2-echo", UNKNOWN_GREETING)
    clock.at(11)
    outside = await client_says(deps, llm, "edge2-1", "Здравствуйте")
    assert actions(outside) == ["silent"]


async def test_human_stepping_into_a_live_talk_is_not_taken_for_a_greeting(deps, llm, clock) -> None:
    """Клиент писал час назад; человек ответил, клиент тут же дописал — бот молчит.

    Быстрый ответ клиента в живом разговоре — обычное дело. Признак автоматики —
    тишина в диалоге до исходящего, а не одна только скорость.
    """
    clock.at(0)
    await client_says(deps, llm, "live-1", "Сколько стоит абонемент?", answer="Подскажу.")

    clock.at(3600)
    entered = await echo(deps, "live-echo", "Добрый день, это администратор, сейчас подскажу")
    assert [d.reason for d in entered] == ["operator_entered"]

    clock.at(3602)
    after = await client_says(deps, llm, "live-2", "Спасибо, жду")
    assert actions(after) == ["silent"], "бот заговорил поверх человека"


async def test_old_talk_twelve_hours_quiet_counts_as_a_new_start(deps, llm, clock) -> None:
    """Клиент писал вчера, сегодня снова пришёл с рекламы — приветствие узнаётся."""
    clock.at(0)
    await client_says(deps, llm, "old-1", "Здравствуйте", answer="Здравствуйте!")

    clock.at(13 * 3600)
    await echo(deps, "old-echo", UNKNOWN_GREETING)
    clock.at(13 * 3600 + 1)
    answer = await client_says(deps, llm, "old-2", "Хочу на пробное", answer="Запишем.")

    assert actions(answer) == ["reply"]


async def test_eleven_hours_quiet_is_still_a_live_talk(deps, llm, clock) -> None:
    """Граница тишины: 11 часов — разговор ещё живой, исходящее значит человека."""
    clock.at(0)
    await client_says(deps, llm, "q11-1", "Здравствуйте", answer="Здравствуйте!")

    clock.at(11 * 3600)
    await echo(deps, "q11-echo", UNKNOWN_GREETING)
    clock.at(11 * 3600 + 1)
    after = await client_says(deps, llm, "q11-2", "Хочу на пробное")

    assert actions(after) == ["silent"]


async def test_manual_pause_from_crm_is_never_lifted_by_timing(deps, llm, clock, sessionmaker) -> None:
    """Пауза, поставленная вручную в CRM, остаётся, даже если тайминг похож на приветствие."""
    import sqlalchemy as sa

    from app.storage.models import EscalationState

    clock.at(0)
    await echo(deps, "man-echo", UNKNOWN_GREETING)
    async with sessionmaker() as session:
        changed = await session.execute(
            sa.update(EscalationState)
            .where(EscalationState.pause_reason == "operator_reply")
            .values(pause_reason="manual")
        )
        assert changed.rowcount == 1
        await session.commit()

    clock.at(1)
    after = await client_says(deps, llm, "man-1", "Здравствуйте")
    assert actions(after) == ["silent"]
