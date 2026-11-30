"""Первое сообщение «Возврата клиентов» пишет администратор сама — дальше ведёт бот.

Владелец 26.11.2026: «менеджер сама напишет каждому стартовое сообщение, дальше уже бот
должен будет проработать сам». Сообщение с номера бота приходит эхом, которого нет в
нашей очереди отправки, и до сих пор означало одно — «в диалог вошёл человек»: бот ставил
себе паузу и молчал, а контакт уходил на проверку («отвечает администратор»).

Для клиента из списка возврата, который давно молчит, такое сообщение — не вход в
разговор, а его начало. Бот паузы не ставит, текст ложится в историю модели со служебной
заметкой (клиент ответит на слова, которых модель не писала), а контакт становится
«отправлено»: ответ клиента ведёт бот, молчание — напоминание и касания.

Живой разговор — не начало. Клиент писал недавно или уже ответил на наше прошлое
сообщение — значит, администратор вошла в разговор, и всё как прежде: бот молчит.

Модуль зовёт приём эха в конвейере (``pipeline._campaign_manual_start``) — лениво и под
страховкой: любой сбой здесь возвращает прежнее поведение, а не ломает приём сообщений.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Final

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.campaign.contacts import MANUAL_STARTABLE, CampaignSegment, CampaignStatus
from app.campaign.messages import Brief, manual_note
from app.core.ignore_list import tail
from app.storage.models import CampaignContact, Conversation, EscalationState

__all__ = ["LIVE_CLIENT", "MORE_WINDOW", "STARTABLE", "ManualStart", "manual_start"]

#: Откуда сообщение администратора начинает круг (см. ``MANUAL_STARTABLE``).
STARTABLE: Final[frozenset[str]] = frozenset(status.value for status in MANUAL_STARTABLE)

#: Клиент писал за это время — разговор живой, сообщение администратора — вход в него.
LIVE_CLIENT: Final[timedelta] = timedelta(hours=12)

#: Начало бывает в несколько сообщений подряд («Здравствуйте!» и следом текст). Пока
#: клиент молчит, следующие в этот срок — то же начало, а не вход человека в разговор.
MORE_WINDOW: Final[timedelta] = timedelta(minutes=30)

#: Паузы, которые начало круга снимает: прошлое сообщение человека с номера бота и
#: вопросы, которые бот сам передавал администратору. Паузу, поставленную вручную в CRM,
#: просьбу клиента позвать человека и сбой сервиса начало не отменяет.
_LIFTABLE_PAUSES: Final[frozenset[str]] = frozenset({"operator_reply", "escalation", "postcheck_fail"})

#: Длиннее — уже не сообщение, а письмо; в карточке CRM хватит и начала.
_MAX_TEXT: Final[int] = 1000


@dataclass(frozen=True, slots=True)
class ManualStart:
    """Сообщение администратора начинает (или продолжает) круг возврата."""

    #: Служебная заметка для истории модели — только у первого сообщения круга.
    note: str | None
    #: Снять паузу, оставшуюся от прошлого сообщения человека или от передачи вопроса.
    lift_pause: bool


async def manual_start(
    session: AsyncSession, conv: Conversation, *, text: str, now: datetime, tz_name: str
) -> ManualStart | None:
    """Начинает круг, если номер — в списке возврата и разговор не живой. ``None`` — нет.

    ``conv`` — диалог эха; его время «клиент писал» берётся, только если клиент
    действительно писал (``msg_in_count``): диалог, заведённый самим эхом, его не имеет.
    """
    body = (text or "").strip()
    key = tail(conv.chat_id)
    if not body or not key:
        return None
    row = next(
        (
            item
            for item in (
                await session.execute(sa.select(CampaignContact).where(CampaignContact.chat_id.like(f"%{key}")))
            ).scalars()
            if tail(item.chat_id) == key
        ),
        None,
    )
    if row is None:
        return None
    client_at = _aware(conv.last_inbound_at) if int(conv.msg_in_count or 0) > 0 else None
    sent_at = _aware(row.sent_at)

    if (
        row.started_by == "manager"
        and row.status == CampaignStatus.SENT.value
        and sent_at is not None
        and now - sent_at <= MORE_WINDOW
        and (client_at is None or client_at <= sent_at)
    ):
        joined = f"{row.approved_text or ''}\n\n{body}".strip()[:_MAX_TEXT]
        await session.execute(
            sa.update(CampaignContact).where(CampaignContact.id == row.id).values(approved_text=joined, updated_at=now)
        )
        return ManualStart(note=None, lift_pause=False)

    if row.status not in STARTABLE:
        return None
    if client_at is not None and now - client_at < LIVE_CLIENT:
        return None
    ours = [
        moment
        for moment in (sent_at, _aware(row.reminder_sent_at), _aware(row.winback_since), _aware(row.winback_last_at))
        if moment is not None
    ]
    if client_at is not None and ours and client_at > max(ours):
        # Клиент ответил на наше прошлое сообщение — разговор идёт, статус поправит рассылка.
        return None
    pause_row = await session.get(EscalationState, conv.id)
    lift = False
    if pause_row is not None and pause_row.paused:
        until = _aware(pause_row.paused_until)
        active = until is None or until > now
        if active and (pause_row.pause_reason or "") not in _LIFTABLE_PAUSES:
            return None
        lift = active

    result = await session.execute(
        sa.update(CampaignContact)
        .where(CampaignContact.id == row.id, CampaignContact.status == row.status)
        .values(
            status=CampaignStatus.SENT.value,
            status_reason=f"Первое сообщение написала администратор {_day(now, tz_name)} — ждём ответа, дальше ведёт бот",
            started_by="manager",
            sent_at=now,
            approved_text=body[:_MAX_TEXT],
            reminder_sent_at=None,
            winback_since=None,
            winback_step=None,
            winback_last_at=None,
            conversation_id=conv.id.hex,
            updated_at=now,
        )
    )
    if not result.rowcount:
        return None
    brief = Brief(
        segment=_segment(row.segment),
        parent_name=row.parent_name,
        child_name=row.child_name,
        summary=row.summary,
        obstacle=row.obstacle,
        next_step=row.next_step,
        note=row.note,
        last_contact_at=_aware(row.last_contact_at),
    )
    return ManualStart(
        note=manual_note(brief, tz_name=tz_name, has_history=int(conv.msg_in_count or 0) > 0),
        lift_pause=lift,
    )


def _segment(value: str) -> CampaignSegment:
    try:
        return CampaignSegment(value)
    except ValueError:
        return CampaignSegment.UNKNOWN


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _day(moment: datetime, tz_name: str) -> str:
    from zoneinfo import ZoneInfo

    try:
        zone = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001 - кривое имя зоны не повод падать
        zone = ZoneInfo("Asia/Almaty")
    return moment.astimezone(zone).strftime("%d.%m")
