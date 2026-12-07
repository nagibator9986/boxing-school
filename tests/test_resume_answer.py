"""«Вернуть бота» отвечает на сообщение, которое висит без ответа (07.12.2026).

Владелец: «а если клиент больше не напишет — мы же по сути потеряли лид из-за молчка».
Заявка 05.12: бот молчал, его вернули через 17 минут, клиент больше не писал — и ответа
не получил никогда. Теперь возврат бота человеком — это и просьба ответить.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from app.core import pause, pipeline, resume_answer
from app.core.pipeline import PipelineDeps, process_inbound
from app.kb import loader as kb_loader
from app.llm.client import FakeLLMClient, FakeTurn
from app.storage.models import Conversation, Message
from app.workers.tasks_resume import resume_answer_cron

from tests.conftest import RecordingQueue, webhook_payload

CHAT_ID = "77015550611"
#: Исходящее с номера, которое бот принял за человека: пауза «до возврата вручную».
HUMAN = "Добрый день! Это школа бокса, администратор."


@pytest.fixture
async def llm() -> FakeLLMClient:
    return FakeLLMClient([])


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


class Clock:
    """Часы конвейера, отсчитанные назад от настоящего «сейчас»: возврат бота и проход
    воркера идут по настоящему времени, переписка — раньше него."""

    def __init__(self, monkeypatch, *, ago: timedelta) -> None:
        self._monkeypatch = monkeypatch
        self.start = datetime.now(tz=timezone.utc) - ago

    def at(self, seconds: float) -> datetime:
        moment = self.start + timedelta(seconds=seconds)
        self._monkeypatch.setattr(pipeline, "_utcnow", lambda: moment)
        return moment

    def real(self) -> None:
        self._monkeypatch.setattr(pipeline, "_utcnow", lambda: datetime.now(tz=timezone.utc))


@pytest.fixture
def clock(monkeypatch) -> Clock:
    return Clock(monkeypatch, ago=timedelta(hours=1))


async def echo(deps, message_id: str, text: str = HUMAN):
    return await process_inbound(deps, webhook_payload(message_id, text, chat_id=CHAT_ID, is_echo=True))


async def client_says(deps, message_id: str, text: str):
    return await process_inbound(deps, webhook_payload(message_id, text, chat_id=CHAT_ID))


async def conversation(deps) -> Conversation:
    async with deps.sessionmaker() as db:
        return (await db.execute(sa.select(Conversation).where(Conversation.chat_id == CHAT_ID))).scalar_one()


async def human_returns_the_bot(deps, *, by: str = "admin") -> None:
    """Кнопка «Вернуть бота» (тот же смысл, что у CRM: время возврата = отметка человека)."""
    conv = await conversation(deps)
    async with deps.sessionmaker() as db:
        await pause.resume(deps.state, db, conv.id, conv.conv_key, by=by)
        await db.commit()


async def silent_lead(deps, llm, clock, *texts: str) -> None:
    """Бот на паузе «ответил человек», клиент пишет — бот молчит."""
    clock.at(0)
    await echo(deps, "lead-echo")
    for index, text in enumerate(texts, 1):
        clock.at(60 * index)
        decisions = await client_says(deps, f"lead-{index}", text)
        assert [d.action.value for d in decisions] == ["silent"]
    assert llm.generate_calls == 0


async def run_pass(deps) -> None:
    await resume_answer_cron({"deps": deps})


def user_texts(request) -> str:
    return "\n".join(
        str(part.get("text") or "")
        for item in request.history
        if item.get("role") == "user"
        for part in item.get("parts") or []
    )


# --------------------------------------------------------------------------- #
# Ответ после возврата
# --------------------------------------------------------------------------- #
async def test_returning_the_bot_answers_the_waiting_message(deps, llm, clock) -> None:
    """Заявка ждёт ответа час; бота вернули — он отвечает сам, с извинением за задержку."""
    await silent_lead(deps, llm, clock, "Хочу записать сына на бесплатное пробное, ему 9 лет")

    await human_returns_the_bot(deps)
    clock.real()
    llm.reset([FakeTurn.answer("Извините за долгий ответ! Запишем. В каком районе удобно?")])
    await run_pass(deps)

    assert llm.generate_calls == 1, "бот не ответил на висящее сообщение"
    request = llm.requests[-1]
    assert "бесплатное пробное" in request.user_text
    history = user_texts(request)
    assert "извинения за долгий ответ" in history, "нет заметки о задержке"
    assert "бесплатное пробное" not in history, "реплика клиента ушла модели дважды"
    assert deps.queue.outbox, "ответ не поставлен в очередь отправки"


async def test_the_bot_answers_once_per_return(deps, llm, clock) -> None:
    await silent_lead(deps, llm, clock, "Сколько стоит абонемент?")

    await human_returns_the_bot(deps)
    clock.real()
    llm.reset([FakeTurn.answer("Подскажу."), FakeTurn.answer("Второй ответ")])
    await run_pass(deps)
    await run_pass(deps)

    assert llm.generate_calls == 1


async def test_several_waiting_messages_get_one_answer(deps, llm, clock) -> None:
    await silent_lead(deps, llm, clock, "Здравствуйте, хочу на пробное", "Ребёнку 7 лет")

    await human_returns_the_bot(deps)
    clock.real()
    llm.reset([FakeTurn.answer("Подходит!")])
    await run_pass(deps)

    assert llm.generate_calls == 1
    assert "Ребёнку 7 лет" in llm.requests[-1].user_text
    assert "хочу на пробное" in llm.requests[-1].user_text


async def test_a_quick_return_needs_no_apology(deps, llm, monkeypatch) -> None:
    """Вернули через пару минут — извиняться не за что."""
    clock = Clock(monkeypatch, ago=timedelta(minutes=3))
    await silent_lead(deps, llm, clock, "Сколько стоит абонемент?")

    await human_returns_the_bot(deps)
    clock.real()
    llm.reset([FakeTurn.answer("Подскажу.")])
    await run_pass(deps)

    assert llm.generate_calls == 1
    assert "извинения" not in user_texts(llm.requests[-1])


async def test_first_touch_is_known_for_a_new_lead_only(deps, llm, clock) -> None:
    """Первое сообщение клиента — начало разговора (метрика «начат диалог»), второе — нет."""
    await silent_lead(deps, llm, clock, "Сколько стоит?")
    conv = await conversation(deps)
    now = datetime.now(tz=timezone.utc)
    async with deps.sessionmaker() as db:
        first = await resume_answer.pending_for(db, conv, resumed_at=now, now=now)
    assert first is not None and first.first_touch

    clock.at(600)
    await echo(deps, "answer-1", "Абонемент 25 000")
    clock.at(660)
    await client_says(deps, "lead-more", "А пробное?")
    async with deps.sessionmaker() as db:
        later = await resume_answer.pending_for(db, conv, resumed_at=now, now=now)
    assert later is not None and later.texts == ("А пробное?",)
    assert not later.first_touch


# --------------------------------------------------------------------------- #
# Когда отвечать нечего
# --------------------------------------------------------------------------- #
async def test_no_answer_when_the_manager_already_replied(deps, llm, clock) -> None:
    await silent_lead(deps, llm, clock, "Сколько стоит абонемент?")
    clock.at(300)
    await echo(deps, "manager-answer", "Абонемент 25 000 тенге")

    await human_returns_the_bot(deps)
    clock.real()
    await run_pass(deps)

    assert llm.generate_calls == 0


async def test_no_answer_when_the_pause_simply_ran_out(deps, llm, clock) -> None:
    """Пауза кончилась по сроку — это не просьба человека ответить."""
    await silent_lead(deps, llm, clock, "Сколько стоит абонемент?")

    await human_returns_the_bot(deps, by="timeout")
    clock.real()
    await run_pass(deps)

    assert llm.generate_calls == 0


async def test_no_answer_when_the_human_paused_the_bot_again(deps, llm, clock) -> None:
    await silent_lead(deps, llm, clock, "Сколько стоит абонемент?")
    await human_returns_the_bot(deps)

    clock.real()
    await echo(deps, "manager-again", "Сейчас подскажу")
    await run_pass(deps)

    assert llm.generate_calls == 0


async def test_a_week_old_message_is_left_to_people(deps, llm, monkeypatch) -> None:
    clock = Clock(monkeypatch, ago=timedelta(days=8))
    await silent_lead(deps, llm, clock, "Сколько стоит абонемент?")

    await human_returns_the_bot(deps)
    clock.real()
    await run_pass(deps)

    assert llm.generate_calls == 0


async def test_six_days_old_message_is_still_answered(deps, llm, monkeypatch) -> None:
    clock = Clock(monkeypatch, ago=timedelta(days=6))
    await silent_lead(deps, llm, clock, "Сколько стоит абонемент?")

    await human_returns_the_bot(deps)
    clock.real()
    llm.reset([FakeTurn.answer("Подскажу.")])
    await run_pass(deps)

    assert llm.generate_calls == 1


# --------------------------------------------------------------------------- #
# Правила по отдельности
# --------------------------------------------------------------------------- #
async def test_only_fresh_human_returns_are_picked_up(deps, llm, clock) -> None:
    await silent_lead(deps, llm, clock, "Сколько стоит?")
    await human_returns_the_bot(deps)
    conv = await conversation(deps)
    now = datetime.now(tz=timezone.utc)

    async with deps.sessionmaker() as db:
        assert [item[0] for item in await resume_answer.human_resumes(db, now=now)] == [conv.id]
        later = now + resume_answer.FRESH + timedelta(minutes=1)
        assert await resume_answer.human_resumes(db, now=later) == []


async def test_a_client_message_after_the_return_is_left_to_the_usual_path(deps, llm, clock) -> None:
    await silent_lead(deps, llm, clock, "Сколько стоит?")
    conv = await conversation(deps)
    async with deps.sessionmaker() as db:
        written = (
            await db.execute(
                sa.select(sa.func.max(Message.created_at)).where(
                    Message.conversation_id == conv.id,
                    Message.author == "client",
                    Message.gemini_content.is_(None),
                )
            )
        ).scalar_one()
        before = written.replace(tzinfo=timezone.utc) - timedelta(seconds=1)
        now = datetime.now(tz=timezone.utc)
        assert await resume_answer.pending_for(db, conv, resumed_at=before, now=now) is None
        assert await resume_answer.pending_for(db, conv, resumed_at=now, now=now) is not None


def test_limits_are_the_agreed_ones() -> None:
    assert resume_answer.FRESH == timedelta(minutes=30)
    assert resume_answer.MAX_AGE == timedelta(days=7)
    assert resume_answer.LATE == timedelta(minutes=10)


# --------------------------------------------------------------------------- #
# Что ответом не считается, повторы, гонки
# --------------------------------------------------------------------------- #
async def _outbox_after_client(deps, *, chat_id: str, state: str) -> None:
    from uuid import uuid4

    from app.storage.models import OutboxMessage

    conv = await conversation(deps)
    now = datetime.now(tz=timezone.utc)
    async with deps.sessionmaker() as db:
        db.add(
            OutboxMessage(
                id=uuid4(),
                conversation_id=conv.id,
                crm_message_id=uuid4(),
                payload={"kind": "bot_reply", "chat_id": chat_id, "text": "…"},
                state=state,
                attempts=1,
                created_at=now,
                updated_at=now,
            )
        )
        await db.commit()


async def test_an_undelivered_reply_is_not_an_answer(deps, llm, clock) -> None:
    await silent_lead(deps, llm, clock, "Сколько стоит?")
    await _outbox_after_client(deps, chat_id=CHAT_ID, state="failed")

    await human_returns_the_bot(deps)
    clock.real()
    llm.reset([FakeTurn.answer("Подскажу.")])
    await run_pass(deps)

    assert llm.generate_calls == 1


async def test_a_card_to_the_manager_is_not_an_answer_to_the_client(deps, llm, clock) -> None:
    await silent_lead(deps, llm, clock, "Сколько стоит?")
    await _outbox_after_client(deps, chat_id="77015550999", state="sent")

    await human_returns_the_bot(deps)
    clock.real()
    llm.reset([FakeTurn.answer("Подскажу.")])
    await run_pass(deps)

    assert llm.generate_calls == 1


async def test_a_sent_reply_to_the_client_is_an_answer(deps, llm, clock) -> None:
    await silent_lead(deps, llm, clock, "Сколько стоит?")
    await _outbox_after_client(deps, chat_id=CHAT_ID, state="sent")

    await human_returns_the_bot(deps)
    clock.real()
    await run_pass(deps)

    assert llm.generate_calls == 0


async def _resumed_at(deps):
    from app.storage.models import EscalationState

    conv = await conversation(deps)
    async with deps.sessionmaker() as db:
        row = await db.get(EscalationState, conv.id)
    return conv, row.resumed_at.replace(tzinfo=timezone.utc)


async def test_paused_between_the_scan_and_the_turn_stays_silent(deps, llm, clock) -> None:
    """Проход нашёл диалог, а человек успел поставить паузу из CRM — бот молчит."""
    from app.types import PauseReason

    await silent_lead(deps, llm, clock, "Сколько стоит?")
    await human_returns_the_bot(deps)
    conv, resumed_at = await _resumed_at(deps)
    clock.real()
    async with deps.sessionmaker() as db:
        await pause.set_pause(
            deps.state, db, conv.id, conv.conv_key, minutes=60, reason=PauseReason.MANUAL,
            now=datetime.now(tz=timezone.utc),
        )
        await db.commit()

    assert await pipeline.answer_after_resume(deps, conv.id, resumed_at=resumed_at) is None
    assert llm.generate_calls == 0


async def test_a_failed_turn_is_not_retried_every_pass(deps, llm, clock, monkeypatch) -> None:
    """Ход без отправки клиенту (сбой, молчание) не повторяется каждые полминуты."""
    calls: list[str] = []

    async def no_send(deps_, inbound, *, text, conv_id, correlation_id, first_touch):
        calls.append(text)
        return pipeline._decision(
            pipeline.DecisionAction.SILENT, "test", inbound=inbound, conv_id=conv_id,
            correlation_id=correlation_id,
        )

    await silent_lead(deps, llm, clock, "Сколько стоит?")
    await human_returns_the_bot(deps)
    conv, resumed_at = await _resumed_at(deps)
    clock.real()
    monkeypatch.setattr(pipeline, "_run_turn", no_send)

    await pipeline.answer_after_resume(deps, conv.id, resumed_at=resumed_at)
    await pipeline.answer_after_resume(deps, conv.id, resumed_at=resumed_at)

    assert calls == ["Сколько стоит?"]


async def test_one_pass_answers_every_returned_dialog(deps, llm, clock) -> None:
    """Вернули бота в двух диалогах — один проход отвечает в обоих."""
    await silent_lead(deps, llm, clock, "Сколько стоит?")
    await human_returns_the_bot(deps)

    other = "77015550612"
    clock.at(0)
    await process_inbound(deps, webhook_payload("o-echo", HUMAN, chat_id=other, is_echo=True))
    clock.at(60)
    await process_inbound(deps, webhook_payload("o-1", "А где зал?", chat_id=other))
    async with deps.sessionmaker() as db:
        second = (await db.execute(sa.select(Conversation).where(Conversation.chat_id == other))).scalar_one()
        await pause.resume(deps.state, db, second.id, second.conv_key, by="admin")
        await db.commit()

    clock.real()
    llm.reset([FakeTurn.answer("Подскажу."), FakeTurn.answer("Зал на Абая.")])
    await run_pass(deps)

    assert llm.generate_calls == 2
