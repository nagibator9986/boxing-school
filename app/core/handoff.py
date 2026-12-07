"""Рабочий номер администратора на случай, когда бот сам ответить не может.

Владелец 07.12.2026: «если закончатся лимиты Gemini или при проблемах с чем-то наружним —
бот перекидывал сюда», на рабочий номер администратора. До этого при сбое модели клиент
слышал «Передаю администратору, он ответит здесь же» — а «здесь» это номер бота, который
администратор открывает не всегда, и клиент ждал ответа неизвестно сколько. Когда сбой
не в одном разговоре, а во всём боте (кончился счёт Gemini), ждать так будет каждый.

Теперь при сбое модели, внешнего сервиса или самого конвейера клиент получает честное
«у меня технический сбой» и номер, по которому ответит человек, а на этот номер уходит
карточка: телефон клиента, его слова и ссылка на диалог в CRM. Клиент не обязан звонить
сам — администратор видит его и может написать первым.

Номер задаёт администратор в CRM («Рабочий номер, если бот не может ответить»); запасной
— переменная сервера ``HANDOFF_CONTACT``. В репозитории номера нет: он публичный. Номера
нет нигде — всё как раньше, «передаю администратору, он ответит здесь же».
"""

from __future__ import annotations

from typing import Any, Final

from app.admin.runtime_settings import notify_targets
from app.notify.templates import format_phone
from app.types import is_group_chat

__all__ = ["OUTAGE", "OUTAGE_PENDING", "OUTAGE_TAIL", "client_phone", "targets"]

#: Клиенту: сбой, вот номер, сообщение передано.
OUTAGE: Final[str] = "error.outage"
#: Хвост к ответу из базы знаний, собранному без модели.
OUTAGE_TAIL: Final[str] = "error.outage_tail"
#: Клиент пишет снова, а вопрос уже у администратора.
OUTAGE_PENDING: Final[str] = "error.outage_pending"


def targets(settings: Any) -> tuple[str, ...]:
    """Куда слать карточку при сбое: номера и групповые чаты из настройки, по порядку."""
    return notify_targets(getattr(settings, "handoff_contact", None) or "")


def client_phone(settings: Any) -> str | None:
    """Номер для клиента — первый телефон настройки. Групповой чат клиенту ни к чему."""
    for target in targets(settings):
        if not is_group_chat(target):
            return format_phone(target) or target
    return None
