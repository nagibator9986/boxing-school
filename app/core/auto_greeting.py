"""Автоприветствие WhatsApp, не узнанное по тексту, узнаётся по времени.

07.12.2026 менеджер: «новые заявки он не видит», «почему показано „бот молчит“? я не
отключала бота». С 04.12 приветствие в чатах из рекламы сменилось и перестало совпадать
со списком «Тексты автоответов WhatsApp» в CRM. Бот принимал его за менеджера, ставил
себе паузу «до возврата вручную» и молчал в каждой новой заявке с рекламы. Так уже было
11.09 — тогда список дополнили названием школы, но новое приветствие не назвало и его.

Текст приветствия владелец меняет в WhatsApp Business сам и помнить о списке в CRM не
обязан. Время не меняется: WhatsApp присылает приветствие и первое сообщение клиента
разом. В журнале 02–06.12 все такие пары пришли в одну-две секунды — и узнанные по
тексту, и неузнанные. Человек, написавший первым, ответа так быстро не получает.

Признак: клиент пишет в диалог, где бот на паузе «ответил человек», а единственное, что
в диалоге было от людей за последние 12 часов, — исходящее с нашего номера за секунды
до этого сообщения. Живой разговор (клиент или человек писали раньше) — не наш случай:
там исходящее с номера по-прежнему значит, что в разговор вошёл человек.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Final
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.storage.models import Message
from app.types import Author

__all__ = ["QUIET", "WINDOW", "greeting_before_client"]

#: Приветствие и сообщение клиента приходят в одну-две секунды; с запасом на очередь Wazzup.
WINDOW: Final[timedelta] = timedelta(seconds=10)

#: Столько диалог молчал до приветствия: иначе это не начало разговора, а его середина.
QUIET: Final[timedelta] = timedelta(hours=12)

_PEOPLE: Final[frozenset[str]] = frozenset({Author.CLIENT.value, Author.OPERATOR.value})


async def greeting_before_client(session: AsyncSession, conv_id: UUID, *, client_at: datetime) -> bool:
    """Исходящее с номера за секунды до сообщения клиента (``client_at``) — автоприветствие?

    Само сообщение клиента уже записано, но в тишину до приветствия не попадает: оно
    позже. Учитываются только живые сообщения: строки истории модели (``gemini_content``)
    — не переписка, а сообщения бота разговора с человеком не начинают.
    """
    client_at = _aware(client_at)
    rows = (
        await session.execute(
            sa.select(Message.author, Message.created_at).where(
                Message.conversation_id == conv_id,
                Message.gemini_content.is_(None),
                Message.author.in_(_PEOPLE),
                Message.created_at >= client_at - WINDOW - QUIET,
            )
        )
    ).all()
    people = [(author, _aware(at)) for author, at in rows if at is not None]
    greeting = [
        at for author, at in people if author == Author.OPERATOR.value and client_at - WINDOW <= at <= client_at
    ]
    if not greeting:
        return False
    first = min(greeting)
    return not any(first - QUIET <= at < first for _, at in people)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
