"""Сбой Gemini или внешнего сервиса — клиенту рабочий номер, на номер карточка.

Владелец 07.12.2026: «если закончатся лимиты Gemini или при проблемах с чем-то наружним —
бот перекидывал сюда». Номер задаётся в CRM, в тестах — вымышленный.
"""

from __future__ import annotations

from typing import Any

import pytest
import sqlalchemy as sa

from app.admin.admin_store import SETTING_SPECS
from app.admin.runtime_settings import RuntimeSettings
from app.core import handoff, pipeline
from app.core.pipeline import PipelineDeps, process_inbound
from app.kb import loader as kb_loader
from app.llm.client import FakeLLMClient, FakeTurn
from app.storage.models import OutboxMessage
from app.types import LLMQuotaError, LLMTimeoutError, OutboundKind

from tests.conftest import CHANNEL_ID, RecordingQueue, webhook_payload

CLIENT = "77015550920"
CLIENT_SHOWN = "+7 701 555 09 20"
#: Рабочий номер так, как его впишет администратор: с восьмёркой и пробелами.
WORK = "8 701 555 07 77"
WORK_CHAT = "77015550777"
WORK_SHOWN = "+7 701 555 07 77"
#: Обычный адресат карточек («Номер для заявок»).
MANAGER = "77015550788"


class QuotaLLM:
    """Кончился счёт Gemini — та ошибка, что приходила с боевого ключа."""

    async def generate(self, req, executor):  # type: ignore[no-untyped-def]
        raise LLMQuotaError("квота Gemini исчерпана: Your prepayment credits are depleted.")

    async def extract_lead(self, rendered, *, lang):  # type: ignore[no-untyped-def]
        raise LLMQuotaError("квота Gemini исчерпана")


class SlowLLM(QuotaLLM):
    async def generate(self, req, executor):  # type: ignore[no-untyped-def]
        raise LLMTimeoutError("Gemini не ответил вовремя")


class BrokenLLM(QuotaLLM):
    async def generate(self, req, executor):  # type: ignore[no-untyped-def]
        raise ConnectionError("generativelanguage.googleapis.com недоступен")


def make_deps(kb, state, sessionmaker, settings, *, llm: Any, owner: dict[str, str] | None = None,
              env: dict[str, Any] | None = None) -> PipelineDeps:
    kb_loader.swap(kb)
    values = {"lead_notify_target": MANAGER, "handoff_contact": WORK} if owner is None else owner
    runtime = RuntimeSettings.from_values(values)
    return PipelineDeps(
        sessionmaker=sessionmaker,
        state=state,
        llm=llm,
        kb=kb_loader.get_snapshot,
        queue=RecordingQueue(),
        settings=settings.model_copy(update={
            "public_base_url": "https://bot.example",
            "wazzup_channel_id_whatsapp": CHANNEL_ID,
            **(env or {}),
        }),
        runtime=lambda: runtime,
    )


async def client_says(deps, number: int, text: str):
    return await process_inbound(deps, webhook_payload(f"h-{number}", text, chat_id=CLIENT))


def to_client(decisions) -> str:
    return "\n".join(out.text or "" for d in decisions for out in d.outbound)


async def cards(sessionmaker, *, alerts: bool = False) -> dict[str, list[str]]:
    """Карточки «нужен живой ответ» по адресатам; ``alerts`` — и технические тревоги."""
    async with sessionmaker() as db:
        payloads = (await db.execute(sa.select(OutboxMessage.payload))).scalars().all()
    found: dict[str, list[str]] = {}
    for payload in payloads:
        if payload and payload.get("kind") == OutboundKind.MANAGER_CARD.value:
            text = str(payload.get("text") or "")
            if text.startswith("ТЕХНИЧЕСКАЯ ТРЕВОГА") and not alerts:
                continue
            found.setdefault(str(payload.get("chat_id")), []).append(text)
    return found


# --------------------------------------------------------------------------- #
# Сбой модели
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("llm", [QuotaLLM(), SlowLLM(), BrokenLLM()], ids=["quota", "timeout", "network"])
async def test_outage_gives_the_client_the_work_number(kb, state, sessionmaker, settings, llm) -> None:
    deps = make_deps(kb, state, sessionmaker, settings, llm=llm)

    decisions = await client_says(deps, 1, "Хочу записать сына на пробное")

    text = to_client(decisions)
    assert WORK_SHOWN in text, text
    assert "технический сбой" in text and "ответит здесь же" not in text, text


async def test_outage_card_reaches_the_work_number_and_the_usual_admin(kb, state, sessionmaker, settings) -> None:
    deps = make_deps(kb, state, sessionmaker, settings, llm=QuotaLLM())

    await client_says(deps, 1, "Хочу записать сына на пробное")

    found = await cards(sessionmaker)
    assert set(found) == {MANAGER, WORK_CHAT}, found
    card = found[WORK_CHAT][0]
    assert CLIENT_SHOWN in card and "Хочу записать сына на пробное" in card, card
    assert "сбой Gemini или внешнего сервиса" in card, card
    assert "https://bot.example/crm/clients/" in card, card


async def test_work_number_that_already_gets_cards_gets_one_copy(kb, state, sessionmaker, settings) -> None:
    deps = make_deps(
        kb, state, sessionmaker, settings, llm=QuotaLLM(),
        owner={"lead_notify_target": WORK, "handoff_contact": WORK},
    )

    await client_says(deps, 1, "Хочу на пробное")

    assert {chat: len(texts) for chat, texts in (await cards(sessionmaker)).items()} == {WORK_CHAT: 1}


async def test_without_a_work_number_nothing_changes(kb, state, sessionmaker, settings) -> None:
    deps = make_deps(kb, state, sessionmaker, settings, llm=QuotaLLM(), owner={"lead_notify_target": MANAGER})

    decisions = await client_says(deps, 1, "Хочу на пробное")

    assert to_client(decisions) == kb.text("error.generic", pipeline.Language.RU)
    assert set(await cards(sessionmaker)) == {MANAGER}


async def test_server_variable_works_until_the_crm_has_a_number(kb, state, sessionmaker, settings) -> None:
    deps = make_deps(
        kb, state, sessionmaker, settings, llm=QuotaLLM(),
        owner={"lead_notify_target": MANAGER}, env={"handoff_contact": WORK},
    )

    assert WORK_SHOWN in to_client(await client_says(deps, 1, "Хочу на пробное"))


async def test_the_crm_number_wins_over_the_server_variable(kb, state, sessionmaker, settings) -> None:
    deps = make_deps(
        kb, state, sessionmaker, settings, llm=QuotaLLM(),
        owner={"lead_notify_target": MANAGER, "handoff_contact": "+7 701 555 08 88"},
        env={"handoff_contact": WORK},
    )

    text = to_client(await client_says(deps, 1, "Хочу на пробное"))

    assert "+7 701 555 08 88" in text and WORK_SHOWN not in text, text


async def test_a_group_chat_is_never_given_to_the_client(kb, state, sessionmaker, settings) -> None:
    """Групповой чат получает карточку, но клиенту он ни к чему: номера для него нет."""
    group = "77015550000-1600000000@g.us"
    deps = make_deps(
        kb, state, sessionmaker, settings, llm=QuotaLLM(),
        owner={"lead_notify_target": MANAGER, "handoff_contact": group},
    )

    decisions = await client_says(deps, 1, "Хочу на пробное")

    assert to_client(decisions) == kb.text("error.generic", pipeline.Language.RU)
    assert group in await cards(sessionmaker)


async def test_the_next_messages_during_the_outage_pause_are_quiet(kb, state, sessionmaker, settings) -> None:
    """Номер клиент уже получил: сообщения во время паузы сбоя не повторяют его и карточку."""
    deps = make_deps(kb, state, sessionmaker, settings, llm=QuotaLLM())

    await client_says(deps, 1, "Хочу на пробное")
    second = to_client(await client_says(deps, 2, "Ау, вы тут?"))

    assert second == "", second
    assert len((await cards(sessionmaker))[WORK_CHAT]) == 1, "вторая карточка на тот же вопрос — шум"


async def test_a_question_already_with_the_admin_gets_the_number_once(kb, state, sessionmaker, settings) -> None:
    """Вопрос уже передан администратору, клиент пишет снова, а модель не отвечает —
    вместо «он ответит здесь же» клиент слышит рабочий номер, один раз."""
    from datetime import datetime, timezone

    from app.core import pause
    from app.storage.models import Conversation
    from app.types import PauseReason

    deps = make_deps(kb, state, sessionmaker, settings, llm=FakeLLMClient([FakeTurn.answer("Здравствуйте!")]))
    await client_says(deps, 1, "Здравствуйте")
    async with sessionmaker() as db:
        conv = (await db.execute(sa.select(Conversation))).scalars().one()
        await pause.set_pause(
            deps.state, db, conv.id, conv.conv_key, minutes=60, reason=PauseReason.ESCALATION,
            now=datetime.now(tz=timezone.utc),
        )
        await db.commit()
    deps.llm = QuotaLLM()

    second = to_client(await client_says(deps, 2, "Ау, вы тут?"))
    third = to_client(await client_says(deps, 3, "Ответьте пожалуйста"))

    assert "уже у администратора" in second and WORK_SHOWN in second, second
    assert third == "", "одно и то же второй раз подряд клиенту не повторяется"


async def test_a_question_the_knowledge_base_answers_gets_the_answer_and_the_number(
    kb, state, sessionmaker, settings
) -> None:
    deps = make_deps(kb, state, sessionmaker, settings, llm=QuotaLLM())

    text = to_client(await client_says(deps, 1, "Сколько стоит абонемент?"))

    assert kb.text("card.price_city_title", pipeline.Language.RU) in text, text
    assert WORK_SHOWN in text, text
    assert kb.text("error.degraded_tail", pipeline.Language.RU) not in text


async def test_kazakh_client_gets_the_number_in_kazakh(kb, state, sessionmaker, settings) -> None:
    deps = make_deps(kb, state, sessionmaker, settings, llm=QuotaLLM())

    text = to_client(await client_says(deps, 1, "Сәлеметсіз бе, балама жазылғым келеді"))

    assert WORK_SHOWN in text and "ақау" in text, text


# --------------------------------------------------------------------------- #
# Не сбой — всё как раньше
# --------------------------------------------------------------------------- #
async def test_an_answer_removed_by_the_fact_check_is_not_an_outage(kb, state, sessionmaker, settings) -> None:
    """Модель ответила, но выдумала цену — это не сбой сервиса: номер клиенту не нужен."""
    llm = FakeLLMClient([FakeTurn.answer("Абонемент стоит 3 тенге в месяц.")])
    deps = make_deps(kb, state, sessionmaker, settings, llm=llm)

    decisions = await client_says(deps, 1, "Сколько стоит абонемент?")

    text = to_client(decisions)
    assert "3 тенге" not in text, "выдуманная цена дошла до клиента"
    assert WORK_SHOWN not in text, text
    assert WORK_CHAT not in await cards(sessionmaker)


async def test_messages_from_the_work_number_are_not_answered(kb, state, sessionmaker, settings) -> None:
    """Администратор отвечает на карточку «принял» — это не вопрос клиента."""
    deps = make_deps(kb, state, sessionmaker, settings, llm=FakeLLMClient([FakeTurn.answer("Здравствуйте!")]))

    decisions = await process_inbound(deps, webhook_payload("w-1", "Принял, позвоню", chat_id=WORK_CHAT))

    assert [d.reason for d in decisions] == ["ignored_number"]


# --------------------------------------------------------------------------- #
# Упал весь конвейер или задача
# --------------------------------------------------------------------------- #
async def test_pipeline_crash_gives_the_number_and_sends_the_card(
    kb, state, sessionmaker, settings, monkeypatch
) -> None:
    deps = make_deps(kb, state, sessionmaker, settings, llm=QuotaLLM())

    async def crash(deps_, inbound):  # type: ignore[no-untyped-def]
        raise RuntimeError("база недоступна")

    monkeypatch.setattr(pipeline, "_process_message", crash)
    decisions = await client_says(deps, 1, "Хочу на пробное")

    assert WORK_SHOWN in to_client(decisions)
    assert "Хочу на пробное" in (await cards(sessionmaker))[WORK_CHAT][0]


async def test_pipeline_crash_without_a_number_keeps_the_old_text(
    kb, state, sessionmaker, settings, monkeypatch
) -> None:
    deps = make_deps(kb, state, sessionmaker, settings, llm=QuotaLLM(), owner={})

    async def crash(deps_, inbound):  # type: ignore[no-untyped-def]
        raise RuntimeError("база недоступна")

    monkeypatch.setattr(pipeline, "_process_message", crash)
    decisions = await client_says(deps, 1, "Хочу на пробное")

    assert to_client(decisions) == kb.text("error.generic", pipeline.Language.RU)
    assert await cards(sessionmaker) == {}


async def test_job_failure_gives_the_number_and_sends_the_card(
    kb, state, sessionmaker, settings, monkeypatch
) -> None:
    """Квота кончилась так, что упала вся задача, — клиент всё равно получает номер."""
    from app.workers import tasks_inbound

    deps = make_deps(kb, state, sessionmaker, settings, llm=QuotaLLM())

    async def quota(deps_, payload):  # type: ignore[no-untyped-def]
        raise LLMQuotaError("квота Gemini исчерпана")

    monkeypatch.setattr(pipeline, "process_inbound", quota)
    await tasks_inbound.process_inbound_job({"deps": deps}, webhook_payload("j-1", "Хочу на пробное", chat_id=CLIENT))

    async with sessionmaker() as db:
        payloads = (await db.execute(sa.select(OutboxMessage.payload))).scalars().all()
    to_the_client = [p["text"] for p in payloads if p.get("chat_id") == CLIENT]
    assert any(WORK_SHOWN in text for text in to_the_client), to_the_client
    assert WORK_CHAT in await cards(sessionmaker)


# --------------------------------------------------------------------------- #
# Настройка
# --------------------------------------------------------------------------- #
def test_the_setting_is_the_last_crm_item() -> None:
    """Последним пунктом: в Telegram-админке настройки выбирают по номеру."""
    assert SETTING_SPECS[-1].key == "handoff_contact"
    assert SETTING_SPECS[-1].kind == "phones"


def test_client_phone_is_formatted_and_groups_are_skipped() -> None:
    settings = RuntimeSettings.from_values({"handoff_contact": f"77015550000-1600000000@g.us, {WORK}"})
    applied = settings.apply_to(pipeline.Settings())

    assert handoff.client_phone(applied) == WORK_SHOWN
    assert handoff.targets(applied) == ("77015550000-1600000000@g.us", WORK_CHAT)


def test_an_empty_crm_value_keeps_the_server_variable() -> None:
    applied = RuntimeSettings.from_values({}).apply_to(pipeline.Settings(handoff_contact=WORK))

    assert handoff.client_phone(applied) == WORK_SHOWN


async def test_the_owner_alert_names_the_work_number(kb, state, sessionmaker, settings) -> None:
    deps = make_deps(kb, state, sessionmaker, settings, llm=QuotaLLM())

    await client_says(deps, 1, "Хочу на пробное")

    alerts = [text for texts in (await cards(sessionmaker, alerts=True)).values() for text in texts
              if text.startswith("ТЕХНИЧЕСКАЯ ТРЕВОГА")]
    assert alerts and WORK_SHOWN in alerts[0], alerts


def test_long_question_and_alert_are_not_cut_at_the_short_limit() -> None:
    """Вопрос клиента и текст тревоги — до 220 знаков, прочие поля — до 120."""
    from app.notify.templates import MAX_FIELD_CHARS, MAX_QUESTION_CHARS, render_alert, render_escalation_card

    long_text = "слово " * 60
    alert = render_alert(long_text, code="x")
    line = next(item for item in alert.splitlines() if item.startswith("Что случилось: "))
    assert MAX_FIELD_CHARS < len(line) - len("Что случилось: ") <= MAX_QUESTION_CHARS + 1

    from datetime import datetime, timezone

    from app.types import EscalationReason

    card = render_escalation_card(
        question=long_text, reason=EscalationReason.LLM_FAILURE, lang=pipeline.Language.RU, phone=None,
        channel=pipeline.ChannelKind.WHATSAPP, dialog_url=None, now=datetime.now(tz=timezone.utc),
    )
    question = next(item for item in card.splitlines() if item.startswith("Вопрос: "))
    assert len(question) - len("Вопрос: ") > MAX_FIELD_CHARS


async def test_work_number_from_the_server_variable_is_not_answered_either(kb, state, sessionmaker, settings) -> None:
    deps = make_deps(
        kb, state, sessionmaker, settings, llm=FakeLLMClient([FakeTurn.answer("Здравствуйте!")]),
        owner={"lead_notify_target": MANAGER}, env={"handoff_contact": WORK},
    )

    decisions = await process_inbound(deps, webhook_payload("w-2", "Принял", chat_id=WORK_CHAT))

    assert [d.reason for d in decisions] == ["ignored_number"]


async def test_job_failure_without_a_number_keeps_the_old_text(kb, state, sessionmaker, settings, monkeypatch) -> None:
    """Без номера — прежняя строка, а не «позвоните администратору: None»."""
    from app.workers import tasks_inbound

    deps = make_deps(kb, state, sessionmaker, settings, llm=QuotaLLM(), owner={"lead_notify_target": MANAGER})

    async def quota(deps_, payload):  # type: ignore[no-untyped-def]
        raise LLMQuotaError("квота Gemini исчерпана")

    monkeypatch.setattr(pipeline, "process_inbound", quota)
    await tasks_inbound.process_inbound_job({"deps": deps}, webhook_payload("j-2", "Хочу на пробное", chat_id=CLIENT))

    async with sessionmaker() as db:
        payloads = (await db.execute(sa.select(OutboxMessage.payload))).scalars().all()
    to_the_client = [p["text"] for p in payloads if p.get("chat_id") == CLIENT]
    assert to_the_client == [kb.text("error.generic", pipeline.Language.RU)], to_the_client
