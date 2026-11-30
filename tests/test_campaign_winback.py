"""Касания «Возврата клиентов» и первое сообщение от администратора (26.11.2026).

Владелец: «вне зависимости от того по какой причине клиент не вышел на связь… если на
последний дожим так и не ответил клиент, мы его помещаем во вкладку возврат клиентов…
написать им через месяц, затем через три месяца и через полгода… менеджер сама напишет
каждому стартовое сообщение, дальше уже бот должен будет проработать сам».

Номера и имена вымышленные: репозиторий публичный.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa

from app.admin.admin_store import AdminStore
from app.admin.runtime_settings import RuntimeSettings
from app.campaign.contacts import (
    BotFacts,
    CampaignSegment,
    CampaignStatus,
    next_touch_at,
    progress,
)
from app.core.pipeline import process_inbound
from app.llm.client import FakeTurn
from app.storage.models import (
    CampaignContact,
    Conversation,
    EscalationState,
    FollowupTask,
    Lead,
    Message,
    OutboxMessage,
)
from app.types import Language
from app.workers import tasks_campaign as campaign
from tests import test_campaign_send as _fixtures
from tests.conftest import CHANNEL_ID, webhook_payload

# Фикстуры рассылки: бот, настройки владельца и файл настроек — те же, что у отправки.
deps = _fixtures.deps
owner = _fixtures.owner
admin_db = _fixtures.admin_db

#: 11:00 по Алматы — внутри часов рассылки по умолчанию (10:00–20:00).
NOW = datetime(2026, 10, 27, 6, 0, tzinfo=UTC)
PHONE = "77015550931"
OTHER = "77015550932"
DAYS = [30.0, 90.0, 180.0]
DAY = timedelta(days=1)


# --------------------------------------------------------------------------- #
# Помощники
# --------------------------------------------------------------------------- #
async def _conv(deps, chat_id: str = PHONE, *, last_inbound: datetime | None, lang: str = "ru",
                blocked: bool = False, chat_type: str = "whatsapp", msg_in: int = 3) -> UUID:
    async with deps.sessionmaker() as session:
        conv = Conversation(
            conv_key=f"{CHANNEL_ID}:{chat_type}:{chat_id}", channel_id=CHANNEL_ID, chat_type=chat_type,
            chat_id=chat_id, last_inbound_at=last_inbound, followup_blocked=blocked, lang=lang,
            msg_in_count=msg_in, contact_name="Айгерим",
        )
        session.add(conv)
        await session.commit()
        return conv.id


async def _fu_last(deps, conv_id: UUID, at: datetime, *, state: str = "sent") -> None:
    async with deps.sessionmaker() as session:
        session.add(FollowupTask(conversation_id=conv_id, kind="fu_last", run_at=at, state=state, attempt=1))
        await session.commit()


async def _lead(deps, conv_id: UUID, status: str = "new", **extra) -> None:
    values = {"child_name": "Арман", "child_age": 8, "child_gender": "male", "phone_source": "channel",
              "status": status, "escalation": False, "messages_count": 4, **extra}
    async with deps.sessionmaker() as session:
        session.add(Lead(conversation_id=conv_id, **values))
        await session.commit()


async def _contact(deps, *, chat_id: str = PHONE, status: CampaignStatus = CampaignStatus.WINBACK,
                   **extra) -> UUID:
    values = {"chat_id": chat_id, "segment": CampaignSegment.FADED.value, "status": status.value,
              "parent_name": "Айгерим", "summary": "Спрашивала про бокс для сына 8 лет", **extra}
    async with deps.sessionmaker() as session:
        row = CampaignContact(**values)
        session.add(row)
        await session.commit()
        return row.id


async def _row(deps, contact_id: UUID) -> CampaignContact:
    async with deps.sessionmaker() as session:
        return await session.get(CampaignContact, contact_id)


async def _rows(deps) -> list[CampaignContact]:
    async with deps.sessionmaker() as session:
        return list((await session.execute(sa.select(CampaignContact))).scalars())


async def _outbox(deps) -> list[OutboxMessage]:
    async with deps.sessionmaker() as session:
        return list((await session.execute(sa.select(OutboxMessage).order_by(OutboxMessage.created_at))).scalars())


async def _collect(deps, *, now: datetime) -> int:
    return await campaign.collect(deps, now=now, policy=deps.kb().policies.campaign, kb=deps.kb(), silent=frozenset())


async def _track(deps, *, now: datetime) -> list[str]:
    return await campaign.track(deps, now=now, policy=deps.kb().policies.campaign, silent=frozenset())


async def _send(deps, owner, *, now: datetime) -> bool:
    return await campaign.send(deps, now=now, kb=deps.kb(), runtime=owner["now"], settings=deps.settings,
                               silent=frozenset(), due=[])


def _at_eleven(moment: datetime) -> datetime:
    """Тот же день, 11:00 по Алматы — внутри часов рассылки."""
    return moment.replace(hour=6, minute=0, second=0, microsecond=0)


def _aware(value: datetime | None) -> datetime | None:
    return campaign._aware(value)


# --------------------------------------------------------------------------- #
# Сроки и статусы — чистые правила
# --------------------------------------------------------------------------- #
def test_touches_count_from_one_moment_not_from_each_other() -> None:
    since = NOW
    assert [next_touch_at(since, step, DAYS) for step in range(3)] == [NOW + 30 * DAY, NOW + 90 * DAY, NOW + 180 * DAY]
    assert next_touch_at(since, 3, DAYS) is None
    assert next_touch_at(None, 0, DAYS) is None
    assert next_touch_at(since, None, DAYS) == NOW + 30 * DAY


def _progress(status: CampaignStatus, facts: BotFacts = BotFacts(), **extra):
    values = dict(now=NOW, sent_at=NOW - 10 * DAY, reminder_sent_at=NOW - 6 * DAY, delivered=True, undelivered=None,
                  remind_after=timedelta(days=3), give_up_after=timedelta(days=4), winback_days=DAYS)
    values.update(extra)
    return progress(status, CampaignSegment.FADED, facts, **values)


def test_silence_after_the_reminder_leads_to_touches_from_the_reminder() -> None:
    step = _progress(CampaignStatus.SENT)
    assert step.decision.status is CampaignStatus.WINBACK and step.winback_since == NOW - 6 * DAY
    # Касаний нет вовсе — как прежде, «не ответил».
    assert _progress(CampaignStatus.SENT, winback_days=()).decision.status is CampaignStatus.NO_ANSWER


def test_an_old_no_answer_joins_the_touches_and_a_finished_round_stays() -> None:
    step = _progress(CampaignStatus.NO_ANSWER)
    assert step.decision.status is CampaignStatus.WINBACK and step.winback_since == NOW - 6 * DAY
    # Касания уже были и кончились — «не ответил» окончательный.
    assert _progress(CampaignStatus.NO_ANSWER, winback_step=3).decision is None


@pytest.mark.parametrize(
    ("facts", "status", "words"),
    [
        (BotFacts(last_inbound_at=NOW - DAY), CampaignStatus.REPLIED, "после касания 1"),
        (BotFacts(lead_status="trial_booked", trial_at=NOW + DAY), CampaignStatus.BOOKED, "Записался"),
        (BotFacts(stop_word=True), CampaignStatus.OPTED_OUT, "не писать"),
        (BotFacts(lead_status="converted"), CampaignStatus.BOUGHT, "Купил"),
        (BotFacts(lead_status="not_target"), CampaignStatus.EXCLUDED, "не целевой"),
    ],
)
def test_what_ends_the_touches(facts: BotFacts, status: CampaignStatus, words: str) -> None:
    step = _progress(CampaignStatus.WINBACK, facts, winback_since=NOW - 40 * DAY, winback_step=1,
                     winback_last_at=NOW - 10 * DAY)
    assert step.decision.status is status and words in step.decision.reason


def test_a_reply_before_entering_the_touches_is_not_a_reply_to_them() -> None:
    step = _progress(CampaignStatus.WINBACK, BotFacts(last_inbound_at=NOW - 50 * DAY), winback_since=NOW - 40 * DAY,
                     winback_step=1)
    assert step.decision is None


def test_an_old_reply_does_not_pull_a_returned_client_out_of_the_touches() -> None:
    """Ответил на рассылку, поговорил с ботом, промолчал на дожим — снова в касаниях.

    Тот прежний ответ был после первого сообщения рассылки, но до нового круга: ответом
    на касания он не считается, иначе контакт тут же уходил бы обратно в «ответил».
    """
    step = _progress(CampaignStatus.WINBACK, BotFacts(last_inbound_at=NOW - 55 * DAY), sent_at=NOW - 60 * DAY,
                     winback_since=NOW - 50 * DAY, winback_step=0)
    assert step.decision is None


def test_after_the_last_touch_the_client_has_time_to_answer() -> None:
    finished = dict(winback_since=NOW - 185 * DAY, winback_step=3)
    assert _progress(CampaignStatus.WINBACK, winback_last_at=NOW - 2 * DAY, **finished).decision is None
    step = _progress(CampaignStatus.WINBACK, winback_last_at=NOW - 5 * DAY, **finished)
    assert step.decision.status is CampaignStatus.NO_ANSWER and "ни на одно касание" in step.decision.reason


def test_an_undelivered_touch_is_said_in_words() -> None:
    step = _progress(CampaignStatus.WINBACK, winback_since=NOW - 40 * DAY, winback_step=1,
                     touch_undelivered="Не доставлено: номера нет в WhatsApp или он недоступен")
    assert step.decision.status is CampaignStatus.UNDELIVERED


def test_every_touch_has_texts_in_both_languages(kb) -> None:
    days = kb.policies.campaign.winback_days
    assert days == DAYS
    for number in range(1, len(days) + 1):
        ru, kk = (kb.i18n.strings[f"campaign.winback_{number}"].get(lang) for lang in (Language.RU, Language.KK))
        assert ru and kk and ru != kk, number
    # Только последнее обещает больше не писать.
    assert "последний раз" in kb.text(f"campaign.winback_{len(days)}", "ru")
    assert all("последний раз" not in kb.text(f"campaign.winback_{n}", "ru") for n in range(1, len(days)))


def test_touches_must_go_later_each_and_have_texts(kb) -> None:
    from app.kb.models import CampaignPolicy, KBSnapshot

    # Без сроков в policies.yaml касаний нет — и прежняя база без их текстов проходит проверку.
    assert CampaignPolicy().winback_days == []
    data = kb.model_dump()
    data["policies"]["campaign"]["winback_days"] = []
    data["i18n"]["strings"] = {k: v for k, v in data["i18n"]["strings"].items() if not k.startswith("campaign.winback_")}
    KBSnapshot.model_validate(data)
    with pytest.raises(ValueError, match="по возрастанию"):
        CampaignPolicy(winback_days=[30, 30, 180])
    with pytest.raises(ValueError, match="больше нуля"):
        CampaignPolicy(winback_days=[0, 90])
    data = kb.model_dump()
    data["policies"]["campaign"]["winback_days"] = [30, 90, 180, 365]
    with pytest.raises(ValueError, match="campaign.winback_4"):
        KBSnapshot.model_validate(data)


# --------------------------------------------------------------------------- #
# Сбор: кто не ответил на дожим — в «Возврат клиентов»
# --------------------------------------------------------------------------- #
async def test_a_silent_client_after_the_last_nudge_joins_the_touches(deps) -> None:
    conv_id = await _conv(deps, last_inbound=NOW - 9 * DAY)
    await _lead(deps, conv_id, gym_id="kzhbi_gasheka_9_3")
    last = NOW - 2 * DAY
    await _fu_last(deps, conv_id, last)

    assert await _collect(deps, now=NOW) == 1

    (row,) = await _rows(deps)
    assert row.status == "winback" and row.segment == "after_nudges" and row.started_by == "nudges"
    assert _aware(row.winback_since) == last and row.winback_step == 0
    assert row.conversation_id == conv_id.hex and row.chat_id == PHONE
    assert row.child_name == "Арман" and "8 лет" in row.summary and "КЖБИ" in row.summary
    assert "первое касание" in row.status_reason
    # Повторный проход ничего не дублирует.
    assert await _collect(deps, now=NOW + timedelta(minutes=1)) == 0
    assert len(await _rows(deps)) == 1


@pytest.mark.parametrize(
    "case",
    ["replied_after", "too_fresh", "stop_word", "booked", "not_whatsapp", "cancelled_step", "silent_number"],
)
async def test_who_does_not_join_after_the_nudges(deps, case: str) -> None:
    last = NOW - 2 * DAY
    conv_id = await _conv(
        deps,
        last_inbound=last + timedelta(hours=1) if case == "replied_after" else NOW - 9 * DAY,
        blocked=case == "stop_word",
        chat_type="instagram" if case == "not_whatsapp" else "whatsapp",
    )
    if case == "booked":
        await _lead(deps, conv_id, status="trial_booked", trial_slot=NOW + DAY)
    await _fu_last(deps, conv_id, NOW - timedelta(hours=3) if case == "too_fresh" else last,
                   state="cancelled" if case == "cancelled_step" else "sent")
    silent = frozenset({PHONE}) if case == "silent_number" else frozenset()

    added = await campaign.collect(deps, now=NOW, policy=deps.kb().policies.campaign, kb=deps.kb(), silent=silent)

    assert added == 0 and await _rows(deps) == []


async def test_a_client_who_answered_and_went_silent_again_starts_a_new_round(deps) -> None:
    conv_id = await _conv(deps, last_inbound=NOW - 9 * DAY)
    contact = await _contact(deps, status=CampaignStatus.REPLIED, winback_since=NOW - 100 * DAY, winback_step=2,
                             replied_at=NOW - 20 * DAY)
    await _fu_last(deps, conv_id, NOW - 2 * DAY)

    assert await _collect(deps, now=NOW) == 1

    row = await _row(deps, contact)
    assert row.status == "winback" and _aware(row.winback_since) == NOW - 2 * DAY and row.winback_step == 0
    # Прежний ответ остаётся в воронке.
    assert row.replied_at is not None


@pytest.mark.parametrize("status", [CampaignStatus.EXCLUDED, CampaignStatus.OPTED_OUT, CampaignStatus.BOUGHT,
                                    CampaignStatus.BOOKED, CampaignStatus.DECLINED])
async def test_a_decision_already_made_is_not_undone_by_the_nudges(deps, status: CampaignStatus) -> None:
    conv_id = await _conv(deps, last_inbound=NOW - 9 * DAY)
    contact = await _contact(deps, status=status)
    await _fu_last(deps, conv_id, NOW - 2 * DAY)

    assert await _collect(deps, now=NOW) == 0
    assert (await _row(deps, contact)).status == status.value


# --------------------------------------------------------------------------- #
# Отправка касаний
# --------------------------------------------------------------------------- #
async def _waiting(deps, *, since: datetime, step: int = 0, lang: str = "ru", **extra) -> tuple[UUID, UUID]:
    conv_id = await _conv(deps, last_inbound=since - 8 * DAY, lang=lang)
    contact = await _contact(deps, winback_since=since, winback_step=step, conversation_id=conv_id.hex,
                             started_by="nudges", **extra)
    return contact, conv_id


async def test_touches_go_at_a_month_three_and_six_and_then_stop(deps, owner) -> None:
    since = NOW - 31 * DAY
    contact, conv_id = await _waiting(deps, since=since)
    kb = deps.kb()

    assert await _send(deps, owner, now=NOW) is True
    row = await _row(deps, contact)
    assert row.winback_step == 1 and _aware(row.winback_last_at) == NOW
    assert "Касание 1 из 3" in row.status_reason and "следующее" in row.status_reason
    (sent,) = await _outbox(deps)
    assert sent.payload["text"] == kb.text("campaign.winback_1", "ru")
    assert sent.crm_message_id == campaign.touch_message_id(contact.hex, 0, since)
    async with deps.sessionmaker() as session:
        history = [m.gemini_content["parts"][0]["text"] for m in (await session.execute(
            sa.select(Message).where(Message.conversation_id == conv_id))).scalars() if m.gemini_content]
    assert history == [kb.text("campaign.winback_1", "ru")], "касание видно модели"

    # Второе — не раньше трёх месяцев от того же момента.
    assert await _send(deps, owner, now=_at_eleven(since + 89 * DAY)) is False
    assert await _send(deps, owner, now=_at_eleven(since + 90 * DAY) + timedelta(hours=1)) is True
    assert await _send(deps, owner, now=_at_eleven(since + 181 * DAY)) is True
    row = await _row(deps, contact)
    assert row.winback_step == 3 and "последнее" in row.status_reason
    assert [item.payload["text"] for item in await _outbox(deps)] == [
        kb.text(f"campaign.winback_{n}", "ru") for n in (1, 2, 3)
    ]
    assert await _send(deps, owner, now=_at_eleven(since + 300 * DAY)) is False

    await _track(deps, now=_at_eleven(since + 190 * DAY))
    assert (await _row(deps, contact)).status == "no_answer"


async def test_a_touch_speaks_the_language_of_the_dialog(deps, owner) -> None:
    await _waiting(deps, since=NOW - 31 * DAY, lang="kk")
    assert await _send(deps, owner, now=NOW) is True
    (sent,) = await _outbox(deps)
    assert sent.payload["text"] == deps.kb().text("campaign.winback_1", Language.KK)
    assert sent.payload["text"].startswith("Сәлеметсіз бе")


async def test_a_new_round_is_a_new_message_for_wazzup(deps) -> None:
    first = campaign.touch_message_id("a" * 32, 0, NOW)
    assert first == campaign.touch_message_id("a" * 32, 0, NOW)
    assert first != campaign.touch_message_id("a" * 32, 0, NOW + 60 * DAY)
    assert first != campaign.touch_message_id("a" * 32, 1, NOW)


@pytest.mark.parametrize("case", ["replied", "stop_word", "human_pause", "booked"])
async def test_no_touch_to_who_answered_stopped_or_is_talking_to_a_human(deps, owner, case: str) -> None:
    contact, conv_id = await _waiting(deps, since=NOW - 31 * DAY)
    async with deps.sessionmaker() as session:
        if case == "replied":
            await session.execute(sa.update(Conversation).where(Conversation.id == conv_id)
                                  .values(last_inbound_at=NOW - DAY))
        elif case == "stop_word":
            await session.execute(sa.update(Conversation).where(Conversation.id == conv_id).values(followup_blocked=True))
        elif case == "human_pause":
            session.add(EscalationState(conversation_id=conv_id, paused=True, pause_reason="operator_reply",
                                        paused_until=NOW + DAY))
        await session.commit()
    if case == "booked":
        await _lead(deps, conv_id, status="trial_booked", trial_slot=NOW + DAY)

    assert await campaign.send_touch(deps, contact.hex, now=NOW, kb=deps.kb(), settings=deps.settings,
                                     silent=frozenset()) is False
    assert await _outbox(deps) == []


async def test_touches_share_the_daily_limit_and_the_pause(deps, owner) -> None:
    owner["now"] = RuntimeSettings.from_values({"bot_enabled": "on", "campaign_daily_limit": "1",
                                                "campaign_hours": "10:00-20:00"})
    await _waiting(deps, since=NOW - 31 * DAY)
    await _contact(deps, chat_id=OTHER, winback_since=NOW - 32 * DAY, winback_step=0, started_by="nudges")

    assert await _send(deps, owner, now=NOW) is True
    assert await _send(deps, owner, now=NOW + timedelta(hours=1)) is False, "лимит дня — один"
    owner["now"] = RuntimeSettings.from_values({"bot_enabled": "on", "campaign_daily_limit": "12",
                                                "campaign_hours": "10:00-20:00"})
    assert await _send(deps, owner, now=NOW + timedelta(minutes=1)) is False, "пауза после касания"
    assert await _send(deps, owner, now=NOW + timedelta(minutes=30)) is True
    # Раньше срок — раньше в очереди: второй контакт ждал дольше и ушёл первым.
    first, second = await _outbox(deps)
    async with deps.sessionmaker() as session:
        chats = [(await session.get(Conversation, item.conversation_id)).chat_id for item in (first, second)]
    assert chats == [OTHER, PHONE]


@pytest.mark.parametrize(
    ("values", "touch", "first"),
    [
        ({"campaign_enabled": "off"}, True, False),                       # по умолчанию «бот ведёт» включено
        ({"campaign_enabled": "on", "winback_enabled": "off"}, False, True),
        ({"campaign_enabled": "off", "winback_enabled": "off"}, False, False),
        ({"bot_enabled": "off", "campaign_enabled": "on"}, False, False),
    ],
)
async def test_two_switches_first_messages_and_what_follows(deps, owner, values, touch: bool, first: bool) -> None:
    owner["now"] = RuntimeSettings.from_values({"bot_enabled": "on", "campaign_daily_limit": "12",
                                                "campaign_hours": "10:00-20:00", **values})
    waiting, _ = await _waiting(deps, since=NOW - 31 * DAY)
    approved = await _contact(deps, chat_id=OTHER, status=CampaignStatus.APPROVED, approved_text="Здравствуйте!",
                              draft_text="Здравствуйте!", approved_at=NOW - DAY)

    await _send(deps, owner, now=NOW)
    await _send(deps, owner, now=NOW + timedelta(minutes=30))

    assert ((await _row(deps, waiting)).winback_step == 1) is touch
    assert ((await _row(deps, approved)).status == "sent") is first


async def test_a_reply_to_a_touch_hands_the_talk_to_the_bot(deps, owner) -> None:
    contact, conv_id = await _waiting(deps, since=NOW - 31 * DAY)
    await _send(deps, owner, now=NOW)
    async with deps.sessionmaker() as session:
        await session.execute(sa.update(Conversation).where(Conversation.id == conv_id)
                              .values(last_inbound_at=NOW + timedelta(hours=2)))
        await session.commit()

    await _track(deps, now=NOW + timedelta(hours=3))

    row = await _row(deps, contact)
    assert row.status == "replied" and "после касания 1" in row.status_reason and row.replied_at is not None


async def test_an_undelivered_touch_and_a_spam_mark_stop_everything(deps, owner, admin_db: Path, monkeypatch) -> None:
    from app.notify import manager

    monkeypatch.setattr(manager, "manager_target", lambda *a, **k: (manager.ChannelKind.WHATSAPP, CHANNEL_ID, "77000000077"))
    store = AdminStore(admin_db)
    store.set("campaign_enabled", "on")
    store.close()
    contact, _ = await _waiting(deps, since=NOW - 31 * DAY)
    await _send(deps, owner, now=NOW)
    async with deps.sessionmaker() as session:
        await session.execute(sa.update(OutboxMessage).values(state="failed", last_error="messagesisspam: spam",
                                                             updated_at=NOW + timedelta(minutes=1)))
        await session.commit()

    await _track(deps, now=NOW + timedelta(minutes=2))

    assert (await _row(deps, contact)).status == "undelivered"
    store = AdminStore(admin_db)
    try:
        assert store.get("campaign_enabled") == "off" and store.get("winback_enabled") == "off"
    finally:
        store.close()


async def test_a_bot_message_and_reminder_then_touches_end_to_end(deps, owner) -> None:
    """Первое сообщение бота → напоминание → тишина → касание через месяц от напоминания."""
    policy = deps.kb().policies.campaign
    conv_id = await _conv(deps, last_inbound=None, msg_in=0)
    sent_at = NOW - timedelta(days=policy.remind_after_days, minutes=5)
    contact = await _contact(deps, status=CampaignStatus.SENT, sent_at=sent_at, conversation_id=conv_id.hex,
                             approved_text="Здравствуйте!")
    async with deps.sessionmaker() as session:
        session.add(OutboxMessage(conversation_id=conv_id, crm_message_id=campaign.first_message_id(contact.hex),
                                  payload={"text": "x"}, state="sent", attempts=1))
        await session.commit()

    due = await _track(deps, now=NOW)
    assert await campaign.send(deps, now=NOW, kb=deps.kb(), runtime=owner["now"], settings=deps.settings,
                               silent=frozenset(), due=due) is True
    reminded = NOW
    await _track(deps, now=NOW + timedelta(days=policy.give_up_after_days, minutes=1))
    row = await _row(deps, contact)
    assert row.status == "winback" and _aware(row.winback_since) == reminded

    month = _at_eleven(reminded + 30 * DAY)
    assert await _send(deps, owner, now=month) is True
    assert (await _row(deps, contact)).winback_step == 1


# --------------------------------------------------------------------------- #
# Первое сообщение пишет администратор — дальше бот
# --------------------------------------------------------------------------- #
def _now() -> datetime:
    return datetime.now(tz=UTC)


async def _from_bot_number(deps, message_id: str, text: str, chat_id: str = PHONE):
    return await process_inbound(deps, webhook_payload(message_id, text, chat_id=chat_id, is_echo=True))


async def _dialog(deps, chat_id: str = PHONE) -> Conversation:
    async with deps.sessionmaker() as session:
        return (await session.execute(sa.select(Conversation).where(Conversation.chat_id == chat_id))).scalar_one()


async def _paused(deps, chat_id: str = PHONE) -> bool:
    conv = await _dialog(deps, chat_id)
    async with deps.sessionmaker() as session:
        row = await session.get(EscalationState, conv.id)
    return bool(row and row.paused)


async def _model_history(deps, conv_id: UUID) -> list[tuple[str, str]]:
    async with deps.sessionmaker() as session:
        rows = (await session.execute(sa.select(Message).where(Message.conversation_id == conv_id)
                                      .order_by(Message.created_at))).scalars()
        return [(m.gemini_content["role"], m.gemini_content["parts"][0]["text"]) for m in rows if m.gemini_content]


async def test_the_managers_first_message_starts_the_round_and_the_bot_answers(deps) -> None:
    contact = await _contact(deps, status=CampaignStatus.NEEDS_CHECK, summary="Спрашивала про бокс для сына 8 лет")
    text = "Здравствуйте! Это школа бокса. Вы спрашивали про занятия для сына — вопрос ещё актуален?"

    decisions = await _from_bot_number(deps, "m-1", text)

    assert [d.reason for d in decisions] == ["campaign_manual_start"]
    assert await _paused(deps) is False
    row = await _row(deps, contact)
    assert row.status == "sent" and row.started_by == "manager" and row.approved_text == text
    assert "написала администратор" in row.status_reason
    conv = await _dialog(deps)
    assert row.conversation_id == conv.id.hex
    # Клиент ещё не писал — и диалог, заведённый эхом, этого не выдаёт.
    assert conv.last_inbound_at is None
    history = await _model_history(deps, conv.id)
    assert history[-1] == ("model", text)
    assert history[-2][0] == "user" and "написала администратор" in history[-2][1] and "бокс для сына" in history[-2][1]

    # Клиент отвечает — отвечает бот, а не тишина «на паузе».
    deps.llm.push(FakeTurn.answer("Отлично! Сколько лет ребёнку?"))
    decisions = await process_inbound(deps, webhook_payload("c-1", "Да, актуально", chat_id=PHONE))
    assert any(out.text for d in decisions for out in d.outbound)
    request = deps.llm.requests[-1]
    assert any(text in str(item) for item in request.history), "модель видит сообщение администратора"

    await _track(deps, now=_now() + timedelta(minutes=1))
    assert (await _row(deps, contact)).status == "replied"


async def test_a_start_in_two_bubbles_is_one_start(deps) -> None:
    contact = await _contact(deps, status=CampaignStatus.DRAFT, draft_text="Черновик?")

    await _from_bot_number(deps, "m-1", "Здравствуйте!")
    decisions = await _from_bot_number(deps, "m-2", "Вы интересовались занятиями — подобрать зал?")

    assert [d.reason for d in decisions] == ["campaign_manual_more"]
    assert await _paused(deps) is False
    row = await _row(deps, contact)
    assert row.approved_text == "Здравствуйте!\n\nВы интересовались занятиями — подобрать зал?"


@pytest.mark.parametrize(
    "case", ["client_just_wrote", "already_replied", "replied_not_yet_tracked", "not_in_list", "manual_pause"]
)
async def test_when_the_managers_message_is_still_a_takeover(deps, case: str) -> None:
    now = _now()
    if case == "client_just_wrote":
        # Ещё «проверить»: клиент сам сейчас переписывается с ботом — администратор вошла в разговор.
        await _contact(deps, status=CampaignStatus.NEEDS_CHECK)
    elif case != "not_in_list":
        status = CampaignStatus.REPLIED if case == "already_replied" else CampaignStatus.WINBACK
        await _contact(deps, status=status, winback_since=now - 40 * DAY, winback_step=1)
    inbound = {
        "client_just_wrote": now - timedelta(hours=1),
        # Ответил на касание два дня назад, а статус рассылка ещё не сдвинула: разговор живой.
        "replied_not_yet_tracked": now - 2 * DAY,
    }.get(case, now - 50 * DAY)
    conv_id = await _conv(deps, last_inbound=inbound)
    if case == "manual_pause":
        async with deps.sessionmaker() as session:
            session.add(EscalationState(conversation_id=conv_id, paused=True, pause_reason="manual",
                                        resume_policy="manual_only"))
            await session.commit()

    decisions = await _from_bot_number(deps, "m-1", "Добрый день, это администратор.")

    assert [d.reason for d in decisions] == ["operator_entered"]
    assert await _paused(deps) is True


async def test_a_leftover_operator_pause_is_lifted_by_the_start(deps) -> None:
    now = _now()
    await _contact(deps, status=CampaignStatus.UNDELIVERED, sent_at=now - 20 * DAY, approved_text="Текст?")
    conv_id = await _conv(deps, last_inbound=now - 60 * DAY)
    async with deps.sessionmaker() as session:
        session.add(EscalationState(conversation_id=conv_id, paused=True, pause_reason="operator_reply",
                                    paused_until=now + DAY))
        session.add(FollowupTask(conversation_id=conv_id, kind="fu_doubt", run_at=now + DAY, state="pending", attempt=0))
        session.add(FollowupTask(conversation_id=conv_id, kind="trial_reminder_2h", run_at=now + DAY, state="pending",
                                 attempt=0))
        await session.commit()

    decisions = await _from_bot_number(deps, "m-1", "Здравствуйте! Подобрать другой день?")

    assert [d.reason for d in decisions] == ["campaign_manual_start"]
    assert await _paused(deps) is False
    async with deps.sessionmaker() as session:
        states = dict((await session.execute(sa.select(FollowupTask.kind, FollowupTask.state)
                                             .where(FollowupTask.conversation_id == conv_id))).all())
    # Дожим снимается — дальше ведёт возврат; напоминание о записанном пробном остаётся.
    assert states == {"fu_doubt": "cancelled", "trial_reminder_2h": "pending"}


async def test_after_the_managers_start_the_bot_reminds_and_touches(deps, owner) -> None:
    """Недоставка прошлой попытки бота не тянет начатое администратором обратно в «не доставлено»."""
    now = _now()
    contact = await _contact(deps, status=CampaignStatus.UNDELIVERED, sent_at=now - 20 * DAY, approved_text="Текст?")
    async with deps.sessionmaker() as session:
        session.add(OutboxMessage(conversation_id=(await _conv(deps, OTHER, last_inbound=None)),
                                  crm_message_id=campaign.first_message_id(contact.hex), payload={"text": "x"},
                                  state="failed", attempts=1, last_error="postmessageerror: x"))
        await session.commit()
    await _from_bot_number(deps, "m-1", "Здравствуйте! Подобрать другой день?")
    started = _aware((await _row(deps, contact)).sent_at)

    policy = deps.kb().policies.campaign
    later = started + timedelta(days=policy.remind_after_days, minutes=1)
    due = await _track(deps, now=later)
    assert due == [contact.hex], "первое сообщение администратора считается доставленным"
    assert (await _row(deps, contact)).status == "sent"
    later = _at_eleven(later) if _at_eleven(later) > later else _at_eleven(later + DAY)
    assert await campaign.send(deps, now=later, kb=deps.kb(), runtime=owner["now"], settings=deps.settings,
                               silent=frozenset(), due=due) is True
    reminded = _aware((await _row(deps, contact)).reminder_sent_at)

    await _track(deps, now=reminded + timedelta(days=policy.give_up_after_days, minutes=1))
    row = await _row(deps, contact)
    assert row.status == "winback" and _aware(row.winback_since) == reminded


async def test_the_business_auto_greeting_is_not_the_managers_start(deps, owner) -> None:
    """Автоответ WhatsApp Business приходит тем же «чужим» эхом — круг он не начинает."""
    owner["now"] = RuntimeSettings.from_values({"bot_enabled": "on", "auto_greeting_texts": "ЖМИ ОТПРАВИТЬ"})
    contact = await _contact(deps, status=CampaignStatus.NEEDS_CHECK)

    decisions = await _from_bot_number(deps, "auto-1", "Здравствуйте! ЖМИ ОТПРАВИТЬ, чтобы получить расписание")

    assert [d.reason for d in decisions] == ["auto_reply"]
    row = await _row(deps, contact)
    assert row.status == "needs_check" and row.started_by is None


async def test_a_failure_in_the_campaign_falls_back_to_the_old_takeover(deps, monkeypatch) -> None:
    from app.campaign import manual

    await _contact(deps, status=CampaignStatus.NEEDS_CHECK)

    async def broken(*args, **kwargs):
        raise RuntimeError("сбой")

    monkeypatch.setattr(manual, "manual_start", broken)
    decisions = await _from_bot_number(deps, "m-1", "Здравствуйте!")
    assert [d.reason for d in decisions] == ["operator_entered"]


async def test_the_new_columns_reach_an_old_table(tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing
    from uuid import uuid4

    from app.storage import db as storage_db
    from app.storage.models import Base
    from app.storage.upgrade import upgrade_sqlite_data

    path = tmp_path / "bot.db"
    engine = storage_db.build_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await engine.dispose()
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("PRAGMA user_version = 1")
        for column in ("started_by", "winback_since", "winback_step", "winback_last_at"):
            conn.execute(f"ALTER TABLE campaign_contact DROP COLUMN {column}")
        conn.execute("INSERT INTO campaign_contact (id, chat_id, channel, segment, status, check_required, created_at,"
                     " updated_at) VALUES (?, ?, 'whatsapp', 'faded', 'no_answer', 1, '2026-10-27', '2026-10-27')",
                     (uuid4().hex, PHONE))

    engine = storage_db.build_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as connection:
        report = await upgrade_sqlite_data(connection, timezone_name="Asia/Almaty")
    await engine.dispose()

    assert report == ["в campaign_contact добавлены колонки: started_by, winback_since, winback_step, winback_last_at"]


# --------------------------------------------------------------------------- #
# Статусы по данным разбора (30.11): «Проверить исход» без человека
# --------------------------------------------------------------------------- #
from app.campaign.contacts import CampaignOutcome, auto_decision  # noqa: E402


@pytest.mark.parametrize(
    ("segment", "trial", "payment", "status", "result"),
    [
        (CampaignSegment.AFTER_TRIAL, "Есть текст о посещении", "Неизвестно", CampaignStatus.READY, CampaignSegment.AFTER_TRIAL),
        (CampaignSegment.FADED, "Есть текст о посещении", "Неизвестно", CampaignStatus.READY, CampaignSegment.AFTER_TRIAL),
        (CampaignSegment.BOOKED_UNKNOWN, "Записан, исход неизвестен", "Неизвестно", CampaignStatus.READY, CampaignSegment.BOOKED_UNKNOWN),
        (CampaignSegment.BOOKED_UNKNOWN, "Сообщено об отмене", "Неизвестно", CampaignStatus.READY, CampaignSegment.NO_SHOW),
        (CampaignSegment.AFTER_TRIAL, "Есть текст о неявке", "Неизвестно", CampaignStatus.READY, CampaignSegment.NO_SHOW),
        # Просил счёт — текст про оплату, даже если был на пробном.
        (CampaignSegment.INVOICE, "Есть текст о посещении", "Запрашивал счёт; оплата неизвестна", CampaignStatus.READY, CampaignSegment.INVOICE),
        (CampaignSegment.LATER, "Обсуждали", "Неизвестно", CampaignStatus.READY, CampaignSegment.LATER),
        (CampaignSegment.FORMER, "Неизвестно", "Неизвестно", CampaignStatus.READY, CampaignSegment.FORMER),
        # Сообщил об оплате — не пишем; «оплата неизвестна» оплатой не считается.
        (CampaignSegment.INVOICE, "Есть текст о посещении", "Сообщил об оплате; учёт не проверен", CampaignStatus.EXCLUDED, CampaignSegment.INVOICE),
        # «Не оплатил» — не оплата, хоть в нём и есть «оплатил».
        (CampaignSegment.INVOICE, "Обсуждали", "Обещал оплатить, но так и не оплатил", CampaignStatus.READY, CampaignSegment.INVOICE),
        # Разбор не понял переписку — пока не писать.
        (CampaignSegment.UNCLEAR, "Неизвестно", "Неизвестно", CampaignStatus.NEEDS_CHECK, CampaignSegment.UNCLEAR),
        (CampaignSegment.LIVE, "Обсуждали", "Неизвестно", CampaignStatus.EXCLUDED, CampaignSegment.LIVE),
    ],
)
def test_a_status_from_the_analysis(segment, trial, payment, status, result) -> None:
    decision = auto_decision(segment, BotFacts(), trial_info=trial, payment_info=payment, now=NOW)
    assert (decision.status, decision.segment) == (status, result)
    assert decision.reason


@pytest.mark.parametrize(
    ("facts", "status", "words"),
    [
        (BotFacts(stop_word=True), CampaignStatus.OPTED_OUT, "стоп"),
        (BotFacts(ignored=True), CampaignStatus.EXCLUDED, "исключений"),
        (BotFacts(lead_status="converted"), CampaignStatus.EXCLUDED, "купил"),
        (BotFacts(lead_status="trial_booked", trial_at=NOW + DAY), CampaignStatus.NEEDS_CHECK, "после него"),
        (BotFacts(lead_status="trial_booked", trial_at=NOW - 5 * DAY), CampaignStatus.READY, "дошёл ли"),
        (BotFacts(human_pause=True), CampaignStatus.NEEDS_CHECK, "администратор"),
        (BotFacts(last_activity_at=NOW - DAY), CampaignStatus.NEEDS_CHECK, "свежий"),
    ],
)
def test_the_bot_knows_better_than_the_file(facts: BotFacts, status: CampaignStatus, words: str) -> None:
    decision = auto_decision(CampaignSegment.AFTER_TRIAL, facts, trial_info="Есть текст о посещении",
                             payment_info="Неизвестно", now=NOW)
    assert decision.status is status and words in decision.reason


async def test_the_worker_sets_statuses_by_the_data_but_never_over_a_human(deps) -> None:
    attended = await _contact(deps, status=CampaignStatus.NEEDS_CHECK, segment=CampaignSegment.AFTER_TRIAL,
                              trial_info="Есть текст о посещении", payment_info="Неизвестно")
    paid = await _contact(deps, chat_id=OTHER, status=CampaignStatus.NEEDS_CHECK, segment=CampaignSegment.INVOICE,
                          payment_info="Сообщил об оплате; учёт не проверен")
    human = await _contact(deps, chat_id="77015550933", status=CampaignStatus.NEEDS_CHECK,
                           segment=CampaignSegment.AFTER_TRIAL, outcome=CampaignOutcome.WRITE.value,
                           checked_at=NOW - DAY, status_reason="Писал боту после проверки — проверить заново")
    wrestler = await _contact(deps, chat_id="77015550934", status=CampaignStatus.NEEDS_CHECK,
                              segment=CampaignSegment.FADED, summary="Спрашивал про борьбу для сына")
    live = await _contact(deps, chat_id="77015550935", status=CampaignStatus.NEEDS_CHECK, segment=CampaignSegment.FADED)
    await _conv(deps, "77015550935", last_inbound=NOW - timedelta(hours=5))

    assert await campaign.autocheck(deps, now=NOW, silent=frozenset()) == 2

    row = await _row(deps, attended)
    assert (row.status, row.segment, row.outcome) == ("ready", "after_trial", "auto")
    assert _aware(row.checked_at) == NOW and "оплатил ли — неизвестно" in row.status_reason
    row = await _row(deps, paid)
    assert (row.status, row.outcome) == ("excluded", "auto") and "сообщил об оплате" in row.status_reason
    assert (await _row(deps, human)).status == "needs_check", "решение человека данные не переписывают"
    assert "другой спорт" in (await _row(deps, wrestler)).status_reason
    row = await _row(deps, live)
    assert row.status == "needs_check" and "свежий" in row.status_reason and row.outcome is None
    # Повторный проход ничего не меняет.
    assert await campaign.autocheck(deps, now=NOW + timedelta(minutes=1), silent=frozenset()) == 0
    # Разговор кончился — через неделю данные ставят статус сами.
    assert await campaign.autocheck(deps, now=NOW + 8 * DAY, silent=frozenset()) == 1
    assert (await _row(deps, live)).status == "ready"
