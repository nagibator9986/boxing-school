"""Настройки, которые владелец меняет на ходу — и которые бот обязан слушать.

До этого модуля таблица ``bot_setting`` была витриной: админка её писала, а
поведение бота определялось переменными окружения, заданными при запуске.
Переключатель в интерфейсе, который ничего не переключает, хуже отсутствующего:
владелец выключает напоминания, видит «выключено» — и клиенты продолжают их
получать.

Здесь настройки превращаются в три вещи, каждая из которых доходит до бота:

* :meth:`RuntimeSettings.apply_to` — накладывает их на :class:`~app.config.Settings`,
  откуда напоминания читают своё расписание и тихие часы;
* :meth:`RuntimeSettings.prompt_block` — короткий блок в системной инструкции:
  так модель узнаёт часы работы администратора и то, платное ли первое занятие;
* :attr:`RuntimeSettings.lead_notify` — читается перед отправкой карточки.

Значения читаются из SQLite при каждом обращении. Это осознанно: таблица
крошечная, чтение локального файла стоит микросекунды, а кеш означал бы, что
правка из CRM доедет до бота «когда-нибудь».
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TYPE_CHECKING, Final

from app.admin.admin_store import COUNT_MAX, SETTING_SPECS, AdminStore
from app.logging_conf import get_logger
from app.types import is_group_chat

if TYPE_CHECKING:  # pragma: no cover - только для аннотаций
    from app.config import Settings

__all__ = [
    "RuntimeSettings",
    "cached_runtime_settings",
    "load_runtime_settings",
    "notify_targets",
    "whatsapp_number",
]

_log = get_logger(__name__)

#: ``21:00-09:00`` → (21, 9). Формат проверяется админкой на вводе.
_RANGE_RE: Final[re.Pattern[str]] = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")

_DEFAULTS: Final[dict[str, str]] = {spec.key: spec.default for spec in SETTING_SPECS}


def whatsapp_number(raw: str | None) -> str:
    """Первый номер из записи владельца в виде chatId WhatsApp: ``7XXXXXXXXXX``.

    «+7 777 000 00 00», «8 777 000 0000» и «777 000 00 00» — один и тот же номер.
    Пустая строка — номера в записи нет.
    """
    for chunk in re.split(r"[,;\n\r]+", raw or ""):
        digits = re.sub(r"\D", "", chunk)
        if len(digits) == 10:
            return "7" + digits
        if len(digits) == 11 and digits[0] in "78":
            return "7" + digits[1:]
    return ""


def notify_targets(raw: str | None) -> tuple[str, ...]:
    """Все адресаты уведомлений из записи владельца, по порядку и без повторов.

    Владелец 22.09.2026: заявки идут администратору и в рабочую группу. Номер
    приводится к chatId WhatsApp, идентификатор группы остаётся как есть.
    """
    found: list[str] = []
    for chunk in re.split(r"[,;\n\r]+", raw or ""):
        value = chunk.strip()
        if not value:
            continue
        target = value if is_group_chat(value) else whatsapp_number(value)
        if target and target not in found:
            found.append(target)
    return tuple(found)


def _parse_range(value: str, fallback: tuple[int, int]) -> tuple[int, int]:
    """Диапазон времени в пару часов. Мусор → ``fallback``, а не исключение.

    Настройка приходит из базы, которую мог править человек руками; уронить из-за
    неё бота нельзя.
    """
    match = _RANGE_RE.match(value or "")
    if not match:
        return fallback
    start, end = int(match.group(1)), int(match.group(3))
    if not (0 <= start <= 23 and 0 <= end <= 23):
        return fallback
    return start, end


def _as_minutes(value: str, fallback: int) -> int:
    """Минуты из строки настройки. Мусор и бессмыслица → ``fallback``.

    Верхняя граница — сутки: пауза длиннее означает «бот выключен в этом
    диалоге навсегда», а для этого есть отдельное решение человека, а не
    случайно введённое число. Ноль — как раз это решение: «молчать, пока бота
    не вернут вручную».
    """
    try:
        minutes = int(str(value).strip())
    except (TypeError, ValueError):
        return fallback
    return min(1440, max(0, minutes))


def _minutes_range(value: str, fallback: tuple[int, int]) -> tuple[int, int]:
    """``10:00-20:00`` → минуты от полуночи (600, 1200). Мусор → ``fallback``."""
    match = _RANGE_RE.match(value or "")
    if not match:
        return fallback
    start_h, start_m, end_h, end_m = (int(part) for part in match.groups())
    if not (0 <= start_h <= 23 and 0 <= end_h <= 23 and start_m < 60 and end_m < 60):
        return fallback
    return start_h * 60 + start_m, end_h * 60 + end_m


def _as_count(value: str, fallback: int) -> int:
    """Счётчик из строки настройки: от нуля до :data:`COUNT_MAX`. Мусор → ``fallback``."""
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return fallback
    return min(COUNT_MAX, max(0, number))


def _as_bool(value: str, fallback: bool) -> bool:
    """Строка настройки в булево. Понимает ``on/off``, ``true/false``, ``1/0``."""
    text = (value or "").strip().lower()
    if text in ("on", "true", "1", "yes", "да"):
        return True
    if text in ("off", "false", "0", "no", "нет"):
        return False
    return fallback


@dataclass(frozen=True, slots=True)
class RuntimeSettings:
    """Снимок настроек владельца на момент чтения."""

    #: Выключатель бота целиком. В базе настроек по умолчанию выключен (см.
    #: ``SETTING_SPECS``); здесь ``True`` — для настроек, собранных без него.
    bot_enabled: bool = True
    followup_enabled: bool = True
    quiet_start: int = 21
    quiet_end: int = 9
    work_start: str = "10:00"
    work_end: str = "20:00"
    lead_notify: bool = True
    #: WhatsApp администратора для карточек заявок, как его вписал владелец.
    #: Пусто — работает ``MANAGER_NOTIFY_TARGET`` из переменных сервера.
    lead_notify_target: str = ""
    #: Чат, куда бот одной строкой пишет о каждой готовой записи: номер или
    #: идентификатор группового чата Wazzup. Бот туда только пишет.
    lead_notify_chat: str = ""
    trial_free: bool = True
    operator_pause_minutes: int = 0
    #: Номера, которым бот не отвечает, как их ввёл владелец. Разбор — в
    #: :mod:`app.core.ignore_list`: здесь строка хранится как есть, чтобы в
    #: интерфейсе она выглядела так же, как её вписали.
    ignored_numbers: str = ""
    #: Текст автоприветствия рекламы; см. ``Settings.auto_greeting_texts``.
    auto_greeting_texts: str = "ЖМИ ОТПРАВИТЬ\nThank you for contacting us"
    #: WhatsApp бухгалтера: ему уходят просьбы выставить счёт. Пусто — администратору.
    accountant_contact: str = ""
    #: Рабочий номер, куда бот отправляет клиента, если сам ответить не может (сбой
    #: Gemini или другого внешнего сервиса). Пусто — ``HANDOFF_CONTACT`` сервера.
    handoff_contact: str = ""
    #: Рассылка «Возврат клиентов»: выключатель, сообщений в день и часы — минуты от
    #: полуночи по часам школы. Без настройки рассылка выключена всегда.
    campaign_enabled: bool = False
    campaign_daily_limit: int = 12
    campaign_hours: tuple[int, int] = (600, 1200)
    #: Бот сам пишет тем, кому уже написали и кто молчит: напоминание и касания.
    winback_enabled: bool = True

    # ------------------------------------------------------------------ чтение
    @classmethod
    def defaults(cls) -> RuntimeSettings:
        """Значения по умолчанию — те же, что показывает админка."""
        return cls.from_values(dict(_DEFAULTS))

    @classmethod
    def from_values(cls, values: dict[str, str]) -> RuntimeSettings:
        """Собирает настройки из сырых строк ``key -> value``."""
        quiet = _parse_range(values.get("quiet_hours", ""), (21, 9))
        work_raw = values.get("work_hours", "") or _DEFAULTS.get("work_hours", "10:00-20:00")
        work_match = _RANGE_RE.match(work_raw)
        work_start = f"{int(work_match.group(1)):02d}:{work_match.group(2)}" if work_match else "10:00"
        work_end = f"{int(work_match.group(3)):02d}:{work_match.group(4)}" if work_match else "20:00"
        return cls(
            bot_enabled=_as_bool(values.get("bot_enabled", ""), True),
            followup_enabled=_as_bool(values.get("followup_enabled", ""), True),
            operator_pause_minutes=_as_minutes(values.get("operator_pause_minutes", ""), 0),
            quiet_start=quiet[0],
            quiet_end=quiet[1],
            work_start=work_start,
            work_end=work_end,
            lead_notify=_as_bool(values.get("lead_notify", ""), True),
            lead_notify_target=(values.get("lead_notify_target", "") or "").strip(),
            lead_notify_chat=(values.get("lead_notify_chat", "") or "").strip(),
            trial_free=_as_bool(values.get("trial_free", ""), True),
            ignored_numbers=(values.get("ignored_numbers", "") or "").strip(),
            auto_greeting_texts=(values.get("auto_greeting_texts", "") or "").strip(),
            accountant_contact=(values.get("accountant_contact", "") or "").strip(),
            handoff_contact=(values.get("handoff_contact", "") or "").strip(),
            campaign_enabled=_as_bool(values.get("campaign_enabled", ""), False),
            campaign_daily_limit=_as_count(values.get("campaign_daily_limit", ""), 12),
            campaign_hours=_minutes_range(values.get("campaign_hours", ""), (600, 1200)),
            winback_enabled=_as_bool(values.get("winback_enabled", ""), True),
        )

    # ------------------------------------------------------------ применение
    def apply_to(self, settings: Settings) -> Settings:
        """Копия конфигурации с наложенными настройками владельца.

        Возвращается копия, а не изменённый оригинал: ``Settings`` кешируется
        процессом и общий на всё приложение — править его на месте значило бы
        менять конфигурацию под ногами у соседних вызовов.
        """
        update: dict[str, object] = {
            # Выключенный бот не пишет и первым: напоминание от молчащего бота читалось
            # бы как его ответ.
            "followup_enabled": self.followup_enabled and self.bot_enabled,
            "followup_quiet_hours_start": self.quiet_start,
            "followup_quiet_hours_end": self.quiet_end,
            "pause_operator_minutes": self.operator_pause_minutes,
            "ignored_numbers": self.ignored_numbers,
            "auto_greeting_texts": self.auto_greeting_texts,
        }
        if notify_targets(self.handoff_contact):
            # Номер из CRM важнее номера из переменных сервера: его меняет администратор.
            update["handoff_contact"] = self.handoff_contact
        targets = notify_targets(self.lead_notify_target)
        if targets:
            # В конфигурации процесса адрес один — первый. Остальным карточка уходит
            # отдельными сообщениями (см. ``_Services.notify_manager``).
            update["manager_notify_target"] = targets[0]
        return settings.model_copy(update=update)

    def prompt_block(self) -> str:
        """Блок для системной инструкции. Пустая строка — если всё по умолчанию.

        В модель уходит только то, что меняет её реплики: часы работы человека и
        платность первого занятия. Напоминания и уведомления о лидах — механика
        бота, модели о ней знать незачем.
        """
        work = (
            f"- Администратор на связи с {self.work_start} до {self.work_end}."
            " Вне этого времени честно скажи, когда с клиентом свяжутся."
        )
        lines = ["НАСТРОЙКИ ШКОЛЫ (заданы администратором, важнее общих правил):", work]
        if not self.trial_free:
            # Дефолт базы знаний — бесплатное пробное; отклонение обязано
            # звучать явно, иначе бот пообещает то, чего больше нет.
            lines.append(
                "- ПЕРВОЕ ЗАНЯТИЕ СЕЙЧАС ПЛАТНОЕ."
                " Не обещай бесплатное пробное ни при каких формулировках вопроса."
            )
        return "\n".join(lines)

    @property
    def fingerprint(self) -> str:
        """Отпечаток значений — ключ кеша системной инструкции.

        Без него правка часов работы не доехала бы до модели: инструкция
        кешируется по ``kb_hash``, а база знаний при смене настройки не меняется.
        """
        raw = "|".join(
            str(part)
            for part in (
                self.followup_enabled,
                self.quiet_start,
                self.quiet_end,
                self.work_start,
                self.work_end,
                self.trial_free,
                self.operator_pause_minutes,
            )
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def load_runtime_settings(path: str | Path) -> RuntimeSettings:
    """Читает настройки из файла ``admin.db``.

    Недоступная база — не повод падать: бот работает на значениях по умолчанию,
    а причина уходит в лог.
    """
    try:
        store = AdminStore(path)
    except Exception as exc:  # noqa: BLE001 - повреждённый файл, права, что угодно
        _log.warning("runtime_settings_unavailable", error=str(exc))
        return RuntimeSettings.defaults()
    try:
        return RuntimeSettings.from_values({spec.key: store.get(spec.key) for spec in SETTING_SPECS})
    finally:
        store.close()


def cached_runtime_settings(
    path: str | Path, *, ttl_seconds: float = 3.0, clock: Callable[[], float] = time.monotonic
) -> Callable[[], RuntimeSettings]:
    """Фабрика настроек владельца с коротким кешем.

    Пайплайн WhatsApp спрашивает настройки до шести раз за ход, а каждое открытие
    ``admin.db`` — это ещё и пишущая транзакция (``CREATE TABLE IF NOT EXISTS``)
    параллельно с CRM и соседними ходами. Правка в CRM доезжает через несколько
    секунд. Если база в этот момент недоступна, остаётся последнее прочитанное
    значение, а не молчаливый откат к настройкам сервера посреди хода.
    """
    state: dict[str, object] = {"value": None, "at": 0.0}

    def load() -> RuntimeSettings:
        now = clock()
        cached = state["value"]
        if isinstance(cached, RuntimeSettings) and now - float(state["at"]) < ttl_seconds:
            return cached
        try:
            value = load_runtime_settings(path)
        except Exception as exc:  # noqa: BLE001 - кеш переживает сбой чтения
            if isinstance(cached, RuntimeSettings):
                _log.warning("runtime_settings_stale", error=type(exc).__name__)
                return cached
            raise
        state["value"], state["at"] = value, now
        return value

    return load
