"""Дожим цепочкой: замолчавшему и не записанному — ряд напоминаний, пока не дойдёт до пробного.

Владелец 20.11.2026: «после ответов бота, если клиент не ответил, надо ряд сообщений
направить с периодичностью, дожимая клиентов, если клиент так и не дошёл до пробного».
До этого дня клиент получал два напоминания за всю жизнь диалога — через полчаса и через
двое суток, — и дальше дожим обрывался: за неделю 13–20.11 ушло 32 первых и 31 второе.

Здесь проверяется сама цепочка, а не тексты: сроки, продолжение после ответа клиента,
обрыв на записи и на последнем шаге, подстановка зала и повтор через месяц.
Номера вымышленные.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.core.pipeline import PipelineDeps, process_inbound
from app.kb import loader as kb_loader
from app.kb.models import KBSnapshot, PoliciesFile
from app.llm.client import FakeLLMClient, FakeTurn
from app.storage.models import Conversation, FollowupTask, Lead, OutboxMessage
from app.types import NUDGE_CHAIN, FollowupKind, Language, LeadStatus

from tests.conftest import RecordingQueue, webhook_payload

UTC = timezone.utc
CHAT_ID = "77015550931"
CHAIN = (FollowupKind.FU_SOFT, FollowupKind.FU_VALUE, FollowupKind.FU_DOUBT, FollowupKind.FU_LAST)


@pytest.fixture
async def llm() -> FakeLLMClient:
    return FakeLLMClient([])


@pytest.fixture
async def deps(kb, state, sessionmaker, settings, llm, monkeypatch) -> PipelineDeps:
    from app.workers import tasks_followup

    # Тихие часы проверяются своими тестами: здесь итог зависел бы от времени на машине.
    monkeypatch.setattr(tasks_followup, "is_quiet_hours", lambda *a, **k: False)
    kb_loader.swap(kb)
    return PipelineDeps(
        sessionmaker=sessionmaker,
        state=state,
        llm=llm,
        kb=kb_loader.get_snapshot,
        queue=RecordingQueue(),
        settings=settings,
    )


async def client_says(deps, llm, message_id: str, text: str, answer: str = "Расскажу подробнее."):
    llm.reset([FakeTurn.answer(answer)])
    return await process_inbound(deps, webhook_payload(message_id, text, chat_id=CHAT_ID))


async def tasks(deps, state: str = "pending") -> dict[str, datetime]:
    """Задачи диалога в этом состоянии: вид → срок."""
    async with deps.sessionmaker() as db:
        rows = (
            await db.execute(sa.select(FollowupTask.kind, FollowupTask.run_at).where(FollowupTask.state == state))
        ).all()
    return {kind: (run_at if run_at.tzinfo else run_at.replace(tzinfo=UTC)) for kind, run_at in rows}


async def conversation(deps) -> Conversation:
    async with deps.sessionmaker() as db:
        return (await db.execute(sa.select(Conversation))).scalars().one()


async def send(deps, kind: FollowupKind) -> tuple[str, str]:
    """Отправляет запланированный шаг сейчас. ``(состояние задачи, текст ушедшего)``."""
    from app.workers import tasks_followup

    async with deps.sessionmaker() as db:
        task = (
            await db.execute(
                sa.select(FollowupTask).where(
                    FollowupTask.kind == kind.value, FollowupTask.state == "pending"
                )
            )
        ).scalars().one()
        task.run_at = datetime.now(tz=UTC)
        await db.commit()
        task_id = task.id
        before = {row for row in (await db.execute(sa.select(OutboxMessage.id))).scalars()}

    await tasks_followup.send_followup_job({"deps": deps, "correlation_id": "test"}, str(task_id))

    async with deps.sessionmaker() as db:
        state = (await db.get(FollowupTask, task_id)).state
        new = [
            row.payload.get("text") or ""
            for row in (await db.execute(sa.select(OutboxMessage))).scalars()
            if row.id not in before
        ]
    return state, "\n".join(new)


async def add_lead(deps, status: LeadStatus, *, gym_id: str | None = None, trial_slot=None) -> None:
    conv = await conversation(deps)
    now = datetime.now(tz=UTC)
    async with deps.sessionmaker() as db:
        existing = (
            await db.execute(sa.select(Lead).where(Lead.conversation_id == conv.id))
        ).scalars().one_or_none()
        if existing is not None:
            # Заявку «думает» бот заводит сам; администратор меняет её статус в CRM.
            existing.status, existing.updated_at = status.value, now
            existing.gym_id, existing.trial_slot = gym_id, trial_slot
            await db.commit()
            return
        db.add(
            Lead(
                id=uuid4(), conversation_id=conv.id, created_at=now, updated_at=now,
                channel="whatsapp", child_name="Арман", child_age=8, child_gender="male",
                phone_source="none", status=status.value, escalation=False, messages_count=1,
                gym_id=gym_id, trial_slot=trial_slot,
            )
        )
        await db.commit()


# --------------------------------------------------------------------------- #
# Цепочка ставится и продолжается
# --------------------------------------------------------------------------- #
async def test_silent_client_gets_the_whole_chain(deps, llm, kb: KBSnapshot) -> None:
    """Клиент спросил и замолчал — назначены все четыре шага, каждый в свой срок."""
    started = datetime.now(tz=UTC)
    await client_says(deps, llm, "ch-1", "А сколько стоит абонемент?")

    pending = await tasks(deps)
    assert set(pending) == {kind.value for kind in CHAIN}
    delays = {rule.event.value: rule.delay_hours for rule in kb.policies.followup_policy}
    for kind, run_at in pending.items():
        assert abs((run_at - started) - timedelta(hours=delays[kind])) < timedelta(minutes=1), kind
    # Порядок шагов — по срокам: прощание последним.
    assert sorted(pending, key=pending.get)[-1] == FollowupKind.FU_LAST.value


async def test_reply_continues_the_chain_instead_of_restarting_it(deps, llm) -> None:
    """Ответил на «остались вопросы?» и снова замолчал — дальше второй шаг, а не первый заново.

    Иначе каждое «подумаем» запускало бы получасовое «остались вопросы?» по кругу.
    """
    await client_says(deps, llm, "ch-2", "А сколько стоит абонемент?")
    state, _ = await send(deps, FollowupKind.FU_SOFT)
    assert state == "sent"
    assert (await conversation(deps)).followup_stage == 1

    answered = datetime.now(tz=UTC)
    await client_says(deps, llm, "ch-3", "Пока думаем, а где ближайший зал?")

    pending = await tasks(deps)
    assert FollowupKind.FU_SOFT.value not in pending, "первый шаг уже уходил"
    assert set(pending) == {k.value for k in CHAIN if k is not FollowupKind.FU_SOFT}
    assert pending[FollowupKind.FU_VALUE.value] - answered > timedelta(hours=23), (
        "срок считается от нового ответа бота"
    )
    assert (await conversation(deps)).followup_stage == 0, "ответ клиента обнуляет счёт «подряд без ответа»"


async def test_all_steps_go_out_one_after_another(deps, llm) -> None:
    """Четыре шага подряд без ответа уходят все: потолок попыток цепочку не обрезает."""
    await client_says(deps, llm, "ch-4", "А сколько стоит абонемент?")

    for kind in CHAIN:
        state, text = await send(deps, kind)
        assert state == "sent", kind
        assert text.strip(), kind

    assert (await conversation(deps)).followup_stage == len(CHAIN)


async def test_last_step_cancels_whatever_is_left(deps, llm) -> None:
    """«Больше не беспокою» — и больше не беспокоим, даже если срок шага поставили позже."""
    await client_says(deps, llm, "ch-5", "А сколько стоит абонемент?")

    state, text = await send(deps, FollowupKind.FU_LAST)

    assert state == "sent"
    assert "беспокоить" in text
    assert await tasks(deps) == {}, "после последнего шага в очереди ничего не осталось"


# --------------------------------------------------------------------------- #
# Что цепочку обрывает
# --------------------------------------------------------------------------- #
async def test_booked_client_is_not_nudged(deps, llm) -> None:
    """Записан на пробное — дожимать некого: шаги не ставятся."""
    await client_says(deps, llm, "ch-6", "Здравствуйте")
    await add_lead(deps, LeadStatus.TRIAL_BOOKED)

    await client_says(deps, llm, "ch-7", "А что взять с собой?")

    assert not set(await tasks(deps)) & {kind.value for kind in NUDGE_CHAIN}


@pytest.mark.parametrize("status", [LeadStatus.TRIAL_BOOKED, LeadStatus.CONVERTED, LeadStatus.NOT_TARGET])
async def test_step_is_dropped_when_lead_was_closed_in_crm(deps, llm, status) -> None:
    """Администратор записал клиента сам, в чат не написав, — шаг, назначенный раньше, не уходит."""
    await client_says(deps, llm, "ch-8", "А сколько стоит абонемент?")
    await add_lead(deps, status)

    state, text = await send(deps, FollowupKind.FU_VALUE)

    assert (state, text) == ("cancelled", "")


async def test_goodbye_keeps_only_the_later_steps(deps, llm, kb: KBSnapshot) -> None:
    """«Спасибо» снимает получасовое напоминание, но не дожим через сутки и дальше."""
    await client_says(deps, llm, "ch-9", "А сколько стоит абонемент?")
    await client_says(deps, llm, "ch-10", "Спасибо!", answer="Пожалуйста!")

    expected = {
        rule.event.value
        for rule in kb.policies.followup_policy
        if rule.event in NUDGE_CHAIN and rule.after_goodbye and rule.max_times > 0
    }
    assert expected, "опора теста: хотя бы один шаг уходит после «спасибо»"
    assert set(await tasks(deps)) == expected
    assert FollowupKind.FU_SOFT.value not in expected


# --------------------------------------------------------------------------- #
# Повтор через месяц и напоминания о пробном
# --------------------------------------------------------------------------- #
async def test_chain_repeats_after_the_window(deps, llm, kb: KBSnapshot) -> None:
    """Вся цепочка ушла больше месяца назад, клиент написал снова — дожим заново."""
    await client_says(deps, llm, "ch-11", "Здравствуйте")
    conv = await conversation(deps)
    days = kb.policies.followup_repeat_after_days
    async with deps.sessionmaker() as db:
        await db.execute(sa.delete(FollowupTask))
        for kind in CHAIN:
            db.add(
                FollowupTask(
                    conversation_id=conv.id, kind=kind.value, state="sent", attempt=1,
                    run_at=datetime.now(tz=UTC) - timedelta(days=days + 1),
                )
            )
        await db.commit()

    await client_says(deps, llm, "ch-12", "А места ещё есть?")

    assert set(await tasks(deps)) == {kind.value for kind in CHAIN}


async def test_chain_does_not_repeat_inside_the_window(deps, llm) -> None:
    """Шаги ушли на прошлой неделе — повторно они не ставятся."""
    await client_says(deps, llm, "ch-13", "Здравствуйте")
    conv = await conversation(deps)
    async with deps.sessionmaker() as db:
        await db.execute(sa.delete(FollowupTask))
        for kind in CHAIN:
            db.add(
                FollowupTask(
                    conversation_id=conv.id, kind=kind.value, state="sent", attempt=1,
                    run_at=datetime.now(tz=UTC) - timedelta(days=5),
                )
            )
        await db.commit()

    await client_says(deps, llm, "ch-14", "А места ещё есть?")

    assert await tasks(deps) == {}


async def test_trial_reminder_is_counted_per_booking(deps, llm) -> None:
    """Утреннее напоминание к прошлой записи не отнимает его у новой.

    До 20.11.2026 счёт шёл за всю жизнь диалога: перенёс запись после того, как
    напоминание к первой ушло, — и ко второй «сегодня в 19:00» уже не приходило.
    """
    await client_says(deps, llm, "ch-15", "Здравствуйте")
    conv = await conversation(deps)
    slot = (datetime.now(tz=UTC) + timedelta(days=3)).replace(hour=14, minute=0, second=0, microsecond=0)
    async with deps.sessionmaker() as db:
        db.add(
            FollowupTask(
                conversation_id=conv.id, kind=FollowupKind.TRIAL_REMINDER_MORNING.value,
                state="sent", attempt=1, run_at=datetime.now(tz=UTC) - timedelta(days=2),
            )
        )
        await db.commit()
    await add_lead(deps, LeadStatus.TRIAL_BOOKED, gym_id="plaza_szm_70", trial_slot=slot)

    await client_says(deps, llm, "ch-16", "Перенесли, всё верно?")

    assert FollowupKind.TRIAL_REMINDER_MORNING.value in await tasks(deps)


async def test_trial_reminders_do_not_eat_the_chain_counter(deps, llm) -> None:
    """Напоминание о записанном пробном не считается шагом дожима."""
    await client_says(deps, llm, "ch-17", "Здравствуйте")
    slot = datetime.now(tz=UTC) + timedelta(hours=5)
    await add_lead(deps, LeadStatus.TRIAL_BOOKED, gym_id="plaza_szm_70", trial_slot=slot)
    await client_says(deps, llm, "ch-18", "Во сколько приходить?")

    state, _ = await send(deps, FollowupKind.TRIAL_REMINDER_2H)

    assert state == "sent"
    assert (await conversation(deps)).followup_stage == 0


# --------------------------------------------------------------------------- #
# Текст: зал, о котором говорили
# --------------------------------------------------------------------------- #
async def test_gym_line_is_dropped_when_the_gym_is_unknown(deps, llm) -> None:
    """Зал не обсуждали — строка «Зал, о котором мы говорили» не уходит, «{gym}» тоже."""
    await client_says(deps, llm, "ch-19", "А сколько стоит абонемент?")

    _, text = await send(deps, FollowupKind.FU_VALUE)

    assert text.strip()
    assert "{" not in text
    assert "говорили" not in text


async def test_gym_comes_from_the_schedule_card_the_client_saw(deps, llm, kb: KBSnapshot) -> None:
    """Бот присылал расписание одного зала — во втором шаге назван именно он."""
    await client_says(deps, llm, "ch-20", "А сколько стоит абонемент?")
    conv = await conversation(deps)
    gym = kb.gym("plaza_szm_70")
    async with deps.sessionmaker() as db:
        db.add(
            OutboxMessage(
                conversation_id=conv.id, crm_message_id=uuid4(), state="sent",
                payload={"kind": "artifact", "artifact_id": f"schedule_{gym.id}", "text": "расписание"},
            )
        )
        await db.commit()

    _, text = await send(deps, FollowupKind.FU_VALUE)

    assert gym.title.get(Language.RU) in text
    assert "говорили" in text


async def test_list_of_all_gyms_does_not_pick_one(deps, llm, kb: KBSnapshot) -> None:
    """Общий список залов зала не называет: выбирать за клиента нельзя."""
    await client_says(deps, llm, "ch-21", "А сколько стоит абонемент?")
    conv = await conversation(deps)
    listing = next(
        (artifact for artifact in kb.media if artifact.render_from == "schedules"), None
    )
    if listing is None:
        pytest.skip("в базе нет общего списка залов")
    async with deps.sessionmaker() as db:
        db.add(
            OutboxMessage(
                conversation_id=conv.id, crm_message_id=uuid4(), state="sent",
                payload={"kind": "artifact", "artifact_id": listing.id, "text": "все залы"},
            )
        )
        await db.commit()

    _, text = await send(deps, FollowupKind.FU_VALUE)

    assert "говорили" not in text


# --------------------------------------------------------------------------- #
# Данные
# --------------------------------------------------------------------------- #
def test_real_texts_exist_in_both_languages(kb: KBSnapshot) -> None:
    """У каждого включённого шага есть текст на обоих языках."""
    for rule in kb.policies.followup_policy:
        if rule.event not in NUDGE_CHAIN or rule.max_times <= 0:
            continue
        phrase = kb.i18n.strings[rule.template_id]
        assert phrase.get(Language.RU) and phrase.get(Language.KK), rule.event


def test_only_the_last_step_promises_silence(kb: KBSnapshot) -> None:
    """«Больше не пишу» обещает только последний шаг: после остальных бот ещё напишет."""
    for rule in kb.policies.followup_policy:
        if rule.event not in NUDGE_CHAIN or rule.event is FollowupKind.FU_LAST:
            continue
        text = kb.text(rule.template_id, Language.RU).lower()
        assert "больше не" not in text and "не пишу" not in text, rule.event


def test_last_step_must_be_the_latest(kb: KBSnapshot) -> None:
    """Срок прощания раньше другого шага — база не сохранится, ошибка видна в CRM."""
    data = kb.policies.model_dump(mode="json")
    for rule in data["followup_policy"]:
        if rule["event"] == FollowupKind.FU_LAST.value:
            rule["delay_hours"] = 1
    with pytest.raises(ValueError, match="fu_last"):
        PoliciesFile.model_validate(data)


def test_switched_off_step_does_not_count_for_the_last_step_rule(kb: KBSnapshot) -> None:
    """Выключенный шаг (0 раз) может стоять позже прощания — он всё равно не уйдёт."""
    data = kb.policies.model_dump(mode="json")
    for rule in data["followup_policy"]:
        if rule["event"] == FollowupKind.FU_DOUBT.value:
            rule["delay_hours"], rule["max_times"] = 500, 0
    PoliciesFile.model_validate(data)


# --------------------------------------------------------------------------- #
# Выкатка: файл правил, правленый в CRM
# --------------------------------------------------------------------------- #
def test_new_steps_reach_a_rules_file_edited_in_crm() -> None:
    """Владелец поменял в CRM срок первого шага — новые шаги из выпуска всё равно доходят.

    Список напоминаний сливается по коду события, а не целиком: иначе правка одного срока
    в CRM оставила бы дожим из двух шагов навсегда.
    """
    import copy
    import subprocess
    from pathlib import Path

    import yaml

    from app.admin.kb_merge import merge3

    root = Path(__file__).resolve().parents[1]
    # Правила, с которыми бот работал до цепочки (выпуск 13.11.2026).
    released = subprocess.run(
        ["git", "show", "565da9c:kb/policies.yaml"], cwd=root, capture_output=True, text=True
    )
    if released.returncode != 0:
        pytest.skip("нет истории git: прошлый выпуск правил взять неоткуда")
    base = yaml.safe_load(released.stdout)
    theirs = yaml.safe_load((root / "kb" / "policies.yaml").read_text(encoding="utf-8"))
    ours = copy.deepcopy(base)
    for rule in ours["followup_policy"]:
        if rule["event"] == FollowupKind.FU_SOFT.value:
            rule["delay_hours"] = 1

    report = merge3(base, ours, theirs)

    rules = {rule["event"]: rule for rule in ours["followup_policy"]}
    assert rules[FollowupKind.FU_SOFT.value]["delay_hours"] == 1, "правка владельца осталась"
    assert rules[FollowupKind.FU_VALUE.value]["delay_hours"] == 24
    assert {FollowupKind.FU_DOUBT.value, FollowupKind.FU_LAST.value} <= set(rules)
    assert [rule["event"] for rule in ours["followup_policy"]][:4] == [kind.value for kind in CHAIN]
    assert report.conflicts == []
    PoliciesFile.model_validate(ours)
