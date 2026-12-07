"""«Вернуть бота» отвечает на сообщение, которое висит без ответа.

07.12.2026, владелец: «а если клиент больше не напишет — мы же по сути потеряли лид из-за
молчка». Кнопка «Вернуть бота» только снимала паузу: бот ждал *следующего* сообщения
клиента. Заявка 05.12 так и осталась без ответа — бота вернули через 17 минут, а клиент
больше не написал. Напоминаний не было тоже: цепочка дожима начинается с ответа бота.

Теперь возврат бота человеком (кнопка в CRM, ``#бот`` в чате) — это и просьба ответить на
то, что клиент написал, пока бот молчал. Проход воркера находит такие диалоги, и бот
отвечает на висящие сообщения одним ходом — с коротким извинением за задержку.

Отвечать нечего, если на сообщения клиента уже ответили: человек с номера (эхо), из CRM
или бот (любая строка очереди отправки в чат клиента). Клиент написал после возврата —
его ведёт обычный путь. Сообщениям старше недели бот не отвечает: в Instagram окно
ответа закрыто, а недельный вопрос — повод для человека, а не для автоответа.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Final
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.storage.models import Conversation, EscalationState, Message, OutboxMessage
from app.types import Author, MsgType, OutboxState

__all__ = [
    "FRESH",
    "LATE",
    "MAX_AGE",
    "Pending",
    "drop_paused_turns",
    "human_resumes",
    "late_note",
    "pending_for",
]

#: Возврат бота старше этого — уже не просьба ответить: его просто не застали.
FRESH: Final[timedelta] = timedelta(minutes=30)

#: Сообщения старше недели бот не поднимает (окно Instagram, устаревший вопрос).
MAX_AGE: Final[timedelta] = timedelta(days=7)

#: Ответ позже этого — с извинением за задержку.
LATE: Final[timedelta] = timedelta(minutes=10)

#: Строки очереди, которые до клиента не дошли и ответом не считаются.
_NOT_SENT: Final[frozenset[str]] = frozenset({OutboxState.FAILED.value, OutboxState.SKIPPED.value})


@dataclass(frozen=True, slots=True)
class Pending:
    """Сообщения клиента без ответа — то, на что бот ответит после возврата."""

    texts: tuple[str, ...]
    first_at: datetime
    last_at: datetime
    last_message_id: str | None
    #: Клиент до этого не писал вовсе: первый ход разговора (меню на «Здравствуйте»).
    first_touch: bool


async def human_resumes(session: AsyncSession, *, now: datetime) -> list[tuple[UUID, datetime]]:
    """Диалоги, куда человек вернул бота за последние :data:`FRESH`: ``(id, когда)``.

    Возврат человеком отмечается тем же моментом в ``operator_last_seen_at`` (CRM,
    ``#бот``); снятие паузы по сроку и новым вопросом клиента эту отметку не ставит.
    Фильтр по времени — в Python: CRM пишет время строкой, и сравнение в SQL зависело бы
    от того, кто писал строку.
    """
    rows = (
        await session.execute(
            sa.select(
                EscalationState.conversation_id,
                EscalationState.resumed_at,
                EscalationState.operator_last_seen_at,
            ).where(EscalationState.paused == sa.false(), EscalationState.resumed_at.is_not(None))
        )
    ).all()
    found: list[tuple[UUID, datetime]] = []
    for conv_id, resumed_at, seen_at in rows:
        resumed = _aware(resumed_at)
        if seen_at is None or _aware(seen_at) < resumed:
            continue
        if now - FRESH <= resumed <= now:
            found.append((conv_id, resumed))
    return found


async def pending_for(
    session: AsyncSession, conv: Conversation, *, resumed_at: datetime, now: datetime
) -> Pending | None:
    """Сообщения клиента, на которые никто не ответил до возврата бота. ``None`` — нечего."""
    messages = (
        await session.execute(
            sa.select(
                Message.author, Message.created_at, Message.text_raw, Message.msg_type, Message.wazzup_message_id
            )
            .where(
                Message.conversation_id == conv.id,
                Message.gemini_content.is_(None),
                Message.author.in_((Author.CLIENT.value, Author.OPERATOR.value)),
            )
            .order_by(Message.created_at)
        )
    ).all()
    answers = [_aware(at) for author, at, *_ in messages if author == Author.OPERATOR.value and at is not None]
    outbox = (
        await session.execute(
            sa.select(OutboxMessage.payload, OutboxMessage.state, OutboxMessage.created_at).where(
                OutboxMessage.conversation_id == conv.id
            )
        )
    ).all()
    answers += [
        _aware(at)
        for payload, state, at in outbox
        if at is not None
        and state not in _NOT_SENT
        and str((payload or {}).get("chat_id") or "") == str(conv.chat_id or "")
    ]
    answered_at = max(answers, default=None)

    clients = [row for row in messages if row[0] == Author.CLIENT.value and row[1] is not None]
    waiting = [row for row in clients if answered_at is None or _aware(row[1]) > answered_at]
    if not waiting:
        return None
    if any(_aware(row[1]) > resumed_at for row in waiting):
        return None
    texts = tuple(
        str(text).strip()
        for _, _, text, msg_type, _ in waiting
        if msg_type == MsgType.TEXT.value and str(text or "").strip()
    )
    if not texts:
        return None
    last_at = _aware(waiting[-1][1])
    if now - last_at > MAX_AGE:
        return None
    return Pending(
        texts=texts,
        first_at=_aware(waiting[0][1]),
        last_at=last_at,
        last_message_id=waiting[-1][4],
        first_touch=len(waiting) == len(clients),
    )


async def drop_paused_turns(session: AsyncSession, conv_id: UUID, *, since: datetime) -> int:
    """Убирает из истории модели реплики клиента, записанные на паузе, — их ответит ход бота.

    На паузе реплика клиента ложится в историю (``_save_paused_message``), чтобы после
    возврата разговор не начался с середины. Ход бота кладёт её туда сам, вместе с
    ответом; без этой уборки модель увидела бы каждую реплику дважды. Убираются только
    реплики клиента после последней реплики модели — и не раньше первой висящей.
    """
    last_model = (
        await session.execute(
            sa.select(sa.func.max(Message.created_at)).where(
                Message.conversation_id == conv_id, Message.gemini_role == "model"
            )
        )
    ).scalar_one_or_none()
    floor = since - timedelta(seconds=1)
    if last_model is not None and _aware(last_model) > floor:
        floor = _aware(last_model)
    rows = (
        await session.execute(
            sa.select(Message.id, Message.created_at).where(
                Message.conversation_id == conv_id,
                Message.gemini_role == "user",
                Message.gemini_content.is_not(None),
            )
        )
    ).all()
    doomed = [row_id for row_id, at in rows if at is not None and _aware(at) > floor]
    if doomed:
        await session.execute(sa.delete(Message).where(Message.id.in_(doomed)))
    return len(doomed)


def late_note(written_at: datetime, *, tz_name: str) -> str:
    """Служебная заметка для модели: ответ запоздал — начать с короткого извинения."""
    from zoneinfo import ZoneInfo

    try:
        zone = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001 - кривое имя зоны не повод падать
        zone = ZoneInfo("Asia/Almaty")
    when = written_at.astimezone(zone).strftime("%d.%m в %H:%M")
    return (
        f"[служебная заметка системы] Следующее сообщение клиент написал {when}, а ответа не "
        "получил: бот был выключен. Начни ответ с короткого извинения за долгий ответ (одна "
        "фраза, без объяснения причин) и ответь по существу."
    )


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
