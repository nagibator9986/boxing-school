"""Администраторы и настройки бота в SQLite.

Отдельный маленький файл рядом с основной базой. Почему не переменные окружения:
чтобы добавить администратора или выключить напоминания, владельцу пришлось бы
править ``.env`` и перезапускать бота — то есть звать программиста. Здесь всё
меняется прямо в чате и переживает перезапуск.

Пароль в базе не хранится: сверяется хеш, а сам пароль живёт в настройках
процесса. Выданные права хранятся по Telegram-id — их и проверяет бот.
"""

from __future__ import annotations

import hmac
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Final

from app.logging_conf import get_logger

__all__ = ["COUNT_MAX", "AdminStore", "AdminUser", "SETTING_SPECS", "SettingSpec"]

_log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class AdminUser:
    """Кому разрешено управлять ботом."""

    telegram_id: int
    title: str
    added_at: str


@dataclass(frozen=True, slots=True)
class SettingSpec:
    """Настройка, которую владелец может менять из чата."""

    key: str
    title: str
    kind: str  # bool | time_range | minutes | count | phones | text
    default: str
    hint: str


#: Верхняя граница настройки-счётчика: больше сообщений рассылки в день — уже не
#: «администратор пишет старым клиентам», а массовая рассылка, за которую WhatsApp
#: блокирует номер.
COUNT_MAX: Final[int] = 100


#: Закрытый список настраиваемого. Всё остальное — код и база знаний, их из чата
#: менять нельзя: там правки требуют валидации, а не свободного ввода.
SETTING_SPECS: Final[tuple[SettingSpec, ...]] = (
    SettingSpec(
        key="followup_enabled",
        title="Напоминания клиентам",
        kind="bool",
        default="on",
        hint="Бот один раз напоминает о себе тем, кто не ответил. Стоп-слова отключают навсегда. Работает на канале WhatsApp/Instagram; в Telegram напоминания пока не отправляются — очередь напоминаний живёт в фоновом воркере.",
    ),
    SettingSpec(
        key="quiet_hours",
        title="Тихие часы",
        kind="time_range",
        default="21:00-09:00",
        hint="В это время бот не пишет первым. Часовой пояс Костаная. Действует на напоминания, то есть вместе с предыдущей настройкой.",
    ),
    SettingSpec(
        key="work_hours",
        title="Часы работы администратора",
        kind="time_range",
        default="10:00-20:00",
        hint="Бот говорит клиенту, когда с ним свяжутся.",
    ),
    SettingSpec(
        key="operator_pause_minutes",
        title="Пауза бота после ответа менеджера",
        kind="minutes",
        default="0",
        hint=(
            "Сколько минут бот молчит в диалоге, где ответил человек. "
            "0 — молчать, пока бота не вернут вручную: строкой #бот в переписке "
            "или кнопкой «Вернуть бота» в карточке клиента. Так разговор, "
            "начатый человеком, остаётся за человеком."
        ),
    ),
    SettingSpec(
        key="ignored_numbers",
        title="Номера без ответа бота",
        kind="phones",
        default="",
        hint=(
            "Тренеры и сотрудники пишут в тот же WhatsApp, что и родители. "
            "Перечислите их номера через запятую или с новой строки — бот не "
            "ответит и не заведёт по ним заявку. Формат записи не важен."
        ),
    ),
    SettingSpec(
        key="auto_greeting_texts",
        title="Тексты автоответов WhatsApp",
        kind="text",
        default="ЖМИ ОТПРАВИТЬ\nThank you for contacting us",
        hint=(
            "Что WhatsApp Business отправляет сам: приветствие в чате из рекламы, "
            "автоответ «мы скоро свяжемся», сообщение вне рабочих часов. Такие "
            "сообщения бот не считает вашим вмешательством и продолжает работать. "
            "Любое другое исходящее означает, что в диалог вошли вы, — и бот "
            "сразу замолкает. Достаточно узнаваемого куска; варианты — с новой строки."
        ),
    ),
    SettingSpec(
        key="lead_notify",
        title="Уведомления о лидах",
        kind="bool",
        default="on",
        hint="Карточка новой заявки приходит всем администраторам.",
    ),
    SettingSpec(
        key="lead_notify_target",
        title="Номер для заявок",
        kind="phones",
        default="",
        hint=(
            "WhatsApp администратора, куда бот присылает карточки готовых записей и "
            "вопросов, на которые нужен человек. Можно несколько номеров через запятую — "
            "карточка уйдёт каждому. Пусто — карточки идут на номер из настроек сервера "
            "(MANAGER_NOTIFY_TARGET). На сообщения с этих номеров бот не отвечает."
        ),
    ),
    SettingSpec(
        key="lead_notify_chat",
        title="Чат для коротких уведомлений",
        kind="phones",
        default="",
        hint=(
            "Куда бот одной строкой пишет о каждой готовой записи: «Записался: имя — зал, "
            "когда». Номер или идентификатор группового чата из Wazzup — целиком, вместе "
            "с «@g.us» (77010000000-1600000000@g.us). Телефон клиента в эту строку не "
            "попадает, и на сообщения из этого чата бот не отвечает."
        ),
    ),
    SettingSpec(
        key="trial_free",
        title="Первое занятие бесплатное",
        kind="bool",
        default="on",
        hint="Выключите, если пробное станет платным — бот перестанет его обещать.",
    ),
    # Владелец 15.10.2026: «бот не понимает, когда человек ходил и просит счёт на оплату.
    # Пускай бот переадресовывает на бухгалтера — бухгалтер выставит счёт». Номер живёт
    # здесь, а не в репозитории: он личный.
    SettingSpec(
        key="accountant_contact",
        title="WhatsApp бухгалтера (счета на оплату)",
        kind="phones",
        default="",
        hint=(
            "Клиент просит выставить счёт — бот даёт ему этот номер и присылает бухгалтеру "
            "карточку с телефоном клиента и его словами. Пусто — такие просьбы уходят "
            "администратору. На сообщения с этого номера бот не отвечает."
        ),
    ),
    # Владелец 19.10.2026: «пока что отключи бота». Выключатель — не переменная сервера,
    # а галочка: включить обратно можно без выпуска. По умолчанию выключен, поэтому
    # бот молчит с первого запуска, пока его не включат здесь же. Последним пунктом:
    # в Telegram-админке настройки выбирают по номеру, и прежние номера не сдвигаются.
    SettingSpec(
        key="bot_enabled",
        title="Бот отвечает клиентам",
        kind="bool",
        default="off",
        hint=(
            "Выключено — бот молчит во всех диалогах: не отвечает и не шлёт напоминания. "
            "Сообщения клиентов по-прежнему видны в CRM, отвечать можно отсюда же. "
            "Включите, когда бот должен снова отвечать сам."
        ),
    ),
    # Возврат клиентов, 27.10.2026. В конце списка — по той же причине, что и выключатель
    # бота: номера прежних пунктов в Telegram-админке не сдвигаются.
    SettingSpec(
        key="campaign_enabled",
        title="Рассылка «Возврат клиентов»: первые сообщения ботом",
        kind="bool",
        default="off",
        hint=(
            "Бот сам отправляет первое сообщение тем, кто давно писал в школу, — только "
            "одобренное в карточке клиента, по одному, с паузами. Если первое сообщение пишет "
            "администратор сама (кнопка «WhatsApp Web» в «Возврате клиентов»), не включайте. "
            "Без включённого бота не идёт. Напоминания и касания — отдельная галочка ниже."
        ),
    ),
    SettingSpec(
        key="campaign_daily_limit",
        title="Сообщений рассылки в день",
        kind="count",
        default="12",
        hint=(
            "Сколько сообщений «Возврата клиентов» бот отправит сам за день: первые, "
            "напоминания и касания вместе (сообщения администратора не в счёт). Начинайте с "
            "малого: много сообщений с одного номера WhatsApp считает спамом. "
            f"Не больше {COUNT_MAX}."
        ),
    ),
    SettingSpec(
        key="campaign_hours",
        title="Часы рассылки",
        kind="time_range",
        default="10:00-20:00",
        hint="Когда бот сам пишет по «Возврату клиентов»: первые сообщения, напоминания и касания. Часовой пояс Костаная.",
    ),
    # Владелец 26.11.2026: первое сообщение пишет администратор сама, «дальше уже бот
    # должен будет проработать сам». Отдельно от рассылки: та шлёт одобренные первые
    # сообщения, а эта галочка — всё, что бот пишет после них: одно напоминание и касания
    # через месяц, три и полгода, в том числе тем, кто не ответил на дожим.
    SettingSpec(
        key="winback_enabled",
        title="Бот сам ведёт «Возврат клиентов»",
        kind="bool",
        default="on",
        hint=(
            "Тем, кому уже написали (бот или администратор) и кто молчит, бот пишет сам: "
            "одно напоминание, затем касания через месяц, три и полгода — по тем же "
            "правилам темпа, что и рассылка (сообщений в день, часы, паузы). Туда же "
            "попадает и тот, кто не ответил на дожим. Ответил — разговор ведёт бот. "
            "Выключено — бот сам не пишет никому из списка."
        ),
    ),
    # Владелец 07.12.2026: «если закончатся лимиты Gemini или при проблемах с чем-то
    # наружним — бот перекидывал сюда» (на рабочий номер администратора). Последним
    # пунктом: номера настроек в Telegram-админке не сдвигаются.
    SettingSpec(
        key="handoff_contact",
        title="Рабочий номер, если бот не может ответить",
        kind="phones",
        default="",
        hint=(
            "Кончились лимиты Gemini или внешний сервис не отвечает — бот честно говорит "
            "клиенту о сбое и даёт этот номер, а на номер присылает карточку: телефон "
            "клиента, его вопрос и ссылку на диалог. Пусто — номер из настроек сервера "
            "(HANDOFF_CONTACT), а если нет и его — «передаю администратору, он ответит "
            "здесь же». На сообщения с этого номера бот не отвечает."
        ),
    ),
)

_SPEC_BY_KEY: Final[dict[str, SettingSpec]] = {s.key: s for s in SETTING_SPECS}


class AdminStore:
    """Список администраторов и настройки бота. Один файл SQLite."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS admin_user ("
            " telegram_id INTEGER PRIMARY KEY,"
            " title TEXT NOT NULL DEFAULT '',"
            " added_at TEXT NOT NULL)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS bot_setting ("
            " key TEXT PRIMARY KEY,"
            " value TEXT NOT NULL,"
            " updated_at TEXT NOT NULL)"
        )
        self._conn.commit()

    # ------------------------------------------------------------ админы
    def is_admin(self, telegram_id: int | str | None) -> bool:
        """Есть ли у пользователя права управления ботом."""
        try:
            uid = int(telegram_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return False
        row = self._conn.execute(
            "SELECT 1 FROM admin_user WHERE telegram_id = ?", (uid,)
        ).fetchone()
        return row is not None

    def grant(self, telegram_id: int, title: str = "") -> bool:
        """Выдаёт права. ``False`` — они уже были."""
        if self.is_admin(telegram_id):
            return False
        self._conn.execute(
            "INSERT INTO admin_user(telegram_id, title, added_at) VALUES (?, ?, ?)",
            (int(telegram_id), (title or "").strip()[:80],
             datetime.now(tz=timezone.utc).isoformat(timespec="seconds")),
        )
        self._conn.commit()
        _log.info("admin_granted", telegram_id=int(telegram_id))
        return True

    def revoke(self, telegram_id: int) -> bool:
        """Отзывает права. ``False`` — такого администратора не было.

        Последнего администратора убрать нельзя: иначе управление ботом
        потеряется, и вернуть его можно будет только паролем заново.
        """
        if len(self.admins()) <= 1 and self.is_admin(telegram_id):
            return False
        cur = self._conn.execute(
            "DELETE FROM admin_user WHERE telegram_id = ?", (int(telegram_id),)
        )
        self._conn.commit()
        return cur.rowcount > 0

    def admins(self) -> list[AdminUser]:
        """Все администраторы в порядке добавления."""
        rows = self._conn.execute(
            "SELECT telegram_id, title, added_at FROM admin_user ORDER BY added_at"
        ).fetchall()
        return [AdminUser(telegram_id=r[0], title=r[1], added_at=r[2]) for r in rows]

    @staticmethod
    def password_matches(candidate: str, expected: str) -> bool:
        """Сравнение пароля постоянным временем.

        Сравнивать строки обычным ``==`` нельзя: время сравнения зависит от того,
        сколько символов совпало, и по нему пароль подбирается посимвольно.
        """
        if not expected:
            return False
        left = sha256((candidate or "").strip().encode()).digest()
        right = sha256(expected.strip().encode()).digest()
        return hmac.compare_digest(left, right)

    # ---------------------------------------------------------- настройки
    def get(self, key: str) -> str:
        """Значение настройки; если не задано — значение по умолчанию."""
        spec = _SPEC_BY_KEY.get(key)
        row = self._conn.execute(
            "SELECT value FROM bot_setting WHERE key = ?", (key,)
        ).fetchone()
        if row:
            return str(row[0])
        return spec.default if spec else ""

    def set(self, key: str, value: str) -> None:
        """Сохраняет настройку. Неизвестный ключ не принимается."""
        if key not in _SPEC_BY_KEY:
            raise KeyError(f"неизвестная настройка: {key}")
        self._conn.execute(
            "INSERT INTO bot_setting(key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            (key, value, datetime.now(tz=timezone.utc).isoformat(timespec="seconds")),
        )
        self._conn.commit()
        _log.info("setting_changed", key=key, value=value)

    def all_settings(self) -> list[tuple[SettingSpec, str]]:
        """Все настройки с текущими значениями — для показа в чате."""
        return [(spec, self.get(spec.key)) for spec in SETTING_SPECS]

    def close(self) -> None:
        """Закрывает соединение."""
        self._conn.close()
