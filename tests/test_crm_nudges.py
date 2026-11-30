"""Дожим в CRM: сроки и тексты цепочки, её итоги и «не дожимать» на карточке клиента.

Владелец 20.11.2026 попросил дожимать замолчавших до пробного цепочкой сообщений, а
12.11.2026 — чтобы всё менялось в CRM. Поэтому тексты шагов правятся рядом со сроками,
а не на странице «Тексты» по служебному ключу. Номера и имена вымышленные.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from crm.views.kb_content import when_text
from tests import test_crm as _crm
from tests.test_crm import form_fields

sandbox = _crm.sandbox
client = _crm.client
editor = _crm.editor

UTC = timezone.utc


def _raw(kb_dir: Path, name: str) -> Any:
    return yaml.safe_load((kb_dir / name).read_text(encoding="utf-8"))


def _ts(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")


def _execute(db: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        return list(conn.execute(sql, params).fetchall())


def _task(db: Path, conv: str, kind: str, state: str, run_at: datetime) -> None:
    _execute(
        db,
        "INSERT INTO followup_task (id, conversation_id, kind, run_at, state, attempt, created_at)"
        " VALUES (?, ?, ?, ?, ?, 0, ?)",
        (f"{conv}-{kind}-{state}-{run_at.timestamp()}", conv, kind, _ts(run_at), state, _ts(run_at)),
    )


# --------------------------------------------------------------------------- #
# Правила: сроки и тексты рядом
# --------------------------------------------------------------------------- #
def test_the_chain_is_shown_with_its_texts(client: Any) -> None:
    page = client.get("/kb/policies").data.decode()

    assert "Дожим" in page
    for step in ("fu_soft", "fu_value", "fu_doubt", "fu_last"):
        assert f"fu::{step}::text_ru" in page, step
    assert "через 3 дня" in page and "через 7 дней" in page, "срок шага словами"


def test_texts_and_goodbye_flag_are_saved_from_the_rules_page(client: Any, sandbox: Any) -> None:
    fields = form_fields(client.get("/kb/policies").data.decode())
    # Браузер отправляет переносы строк как \r\n.
    fields["fu::fu_value::text_ru"] = "Здравствуйте!\r\nЗал: {gym_title}.\r\nЗаписать?"
    fields["fu::fu_soft::after_goodbye"] = "1"
    fields["followup_repeat_after_days"] = "45"

    page = client.post("/kb/policies", data=fields, follow_redirects=True).data.decode()

    assert "Правила сохранены" in page, page[:1500]
    phrases = _raw(sandbox.kb_dir, "i18n.yaml")["strings"]
    assert phrases["followup.fu_value"]["ru"] == "Здравствуйте!\nЗал: {gym_title}.\nЗаписать?"
    doc = _raw(sandbox.kb_dir, "policies.yaml")
    rules = {rule["event"]: rule for rule in doc["followup_policy"]}
    assert rules["fu_soft"]["after_goodbye"] is True
    assert rules["fu_value"]["after_goodbye"] is True, "не тронутое не меняется"
    assert doc["followup_repeat_after_days"] == 45


def test_saving_unchanged_rules_leaves_the_texts_file_alone(client: Any, sandbox: Any) -> None:
    """Сохранение без правок не трогает фразы — иначе слияние с выпуском видело бы ложные правки."""
    before = (sandbox.kb_dir / "i18n.yaml").read_bytes()
    fields = form_fields(client.get("/kb/policies").data.decode())

    page = client.post("/kb/policies", data=fields, follow_redirects=True).data.decode()

    assert "Правила сохранены" in page
    assert (sandbox.kb_dir / "i18n.yaml").read_bytes() == before
    rules = {rule["event"]: rule for rule in _raw(sandbox.kb_dir, "policies.yaml")["followup_policy"]}
    assert "after_goodbye" not in rules["fu_soft"], "ключ по умолчанию не дописывается"


def test_farewell_before_other_steps_is_refused(client: Any, sandbox: Any) -> None:
    before = (sandbox.kb_dir / "policies.yaml").read_bytes()
    fields = form_fields(client.get("/kb/policies").data.decode())
    fields["fu::fu_last::delay_hours"] = "2"

    page = client.post("/kb/policies", data=fields, follow_redirects=True).data.decode()

    assert "должно уходить позже остальных шагов" in page, page[:1500]
    assert "Правила сохранены" not in page
    assert (sandbox.kb_dir / "policies.yaml").read_bytes() == before


def test_multiline_texts_page_does_not_turn_newlines_into_crlf(client: Any, sandbox: Any) -> None:
    """Страница «Тексты» хранит переносы как \\n, как и файл выпуска."""
    key = "followup.trial_reminder_morning"
    original = _raw(sandbox.kb_dir, "i18n.yaml")["strings"][key]["ru"]
    assert "\n" in original, "опора теста: текст многострочный"
    fields = form_fields(client.get("/kb/texts").data.decode())
    fields[f"s::{key}::ru"] = original.replace("\n", "\r\n")

    page = client.post("/kb/texts", data=fields, follow_redirects=True).data.decode()

    assert "Ничего не изменилось" in page, "те же строки с \\r\\n — не правка"
    assert _raw(sandbox.kb_dir, "i18n.yaml")["strings"][key]["ru"] == original


@pytest.mark.parametrize(
    ("hours", "words"),
    [(0.5, "через 30 минут"), (1, "через 1 час"), (3, "через 3 часа"), (24, "через 1 день"),
     (72, "через 3 дня"), (168, "через 7 дней"), (36, "через 36 часов"), (-2, "за 2 часа до занятия"),
     (1.5, "через 1.5 часа")],
)
def test_delays_are_said_in_words(hours: float, words: str) -> None:
    assert when_text(hours) == words


# --------------------------------------------------------------------------- #
# Итоги дожима
# --------------------------------------------------------------------------- #
def test_stats_count_replies_and_bookings_per_step(client: Any, sandbox: Any) -> None:
    db = sandbox.bot_db
    now = datetime.now(tz=UTC)
    for conv in ("n1", "n2"):
        _execute(
            db,
            "INSERT INTO conversation (id, conv_key, channel_id, chat_type, chat_id, lang, lang_locked,"
            " state, msg_in_count, msg_out_count, bot_miss_count, followup_stage, followup_blocked,"
            " created_at, updated_at) VALUES (?, ?, 'wa', 'whatsapp', ?, 'ru', 0, 'new', 1, 1, 0, 0, 0, ?, ?)",
            (conv, f"wa:whatsapp:{conv}", f"7701555{conv}", _ts(now), _ts(now)),
        )
    # n1: первый шаг без ответа, второй — ответил и записался.
    _task(db, "n1", "fu_soft", "sent", now - timedelta(days=3))
    _task(db, "n1", "fu_value", "sent", now - timedelta(days=2))
    _execute(
        db,
        "INSERT INTO message (id, conversation_id, direction, author, msg_type, text_raw, status, created_at)"
        " VALUES ('r1', 'n1', 'in', 'client', 'text', 'Давайте в среду', 'inbound', ?)",
        (_ts(now - timedelta(days=1)),),
    )
    _execute(
        db,
        "INSERT INTO lead (id, conversation_id, created_at, updated_at, channel, child_name, child_age,"
        " child_gender, phone_source, status, escalation, messages_count)"
        " VALUES ('ln1', 'n1', ?, ?, 'whatsapp', 'Арман', 8, 'male', 'none', 'trial_booked', 0, 3)",
        (_ts(now - timedelta(days=1)), _ts(now - timedelta(days=1))),
    )
    # n2: один шаг, тишина. Шаг старше периода не считается.
    _task(db, "n2", "fu_soft", "sent", now - timedelta(hours=5))
    _task(db, "n2", "fu_value", "sent", now - timedelta(days=90))

    page = client.get("/kb/policies").data.decode()

    from crm.app import create_app

    with create_app(sandbox).app_context():
        from crm.botdb import BotData

        stats = BotData(sandbox.bot_db).nudge_stats(days=30)
    assert (stats.clients, stats.booked_clients) == (2, 1)
    assert (stats.steps["fu_soft"].sent, stats.steps["fu_soft"].replied, stats.steps["fu_soft"].booked) == (2, 0, 0)
    assert (stats.steps["fu_value"].sent, stats.steps["fu_value"].replied, stats.steps["fu_value"].booked) == (1, 1, 1)
    assert "из них записались на пробное: 1" in page


# --------------------------------------------------------------------------- #
# Карточка клиента
# --------------------------------------------------------------------------- #
def test_client_card_shows_planned_steps_and_stops_them(client: Any, sandbox: Any) -> None:
    db = sandbox.bot_db
    soon = datetime.now(tz=UTC) + timedelta(hours=20)
    _task(db, "c1", "fu_value", "pending", soon)
    _task(db, "c1", "fu_soft", "sent", datetime.now(tz=UTC) - timedelta(hours=3))

    page = client.get("/clients/c1").data.decode()
    assert "Приглашение на бесплатное пробное" in page
    assert "Уже ушло" in page

    page = client.post("/clients/c1/nudges-off", follow_redirects=True).data.decode()

    assert "Дожим выключен" in page
    assert _execute(db, "SELECT followup_blocked FROM conversation WHERE id = 'c1'")[0][0] == 1
    assert _execute(db, "SELECT COUNT(*) FROM followup_task WHERE conversation_id = 'c1' AND state = 'pending'")[0][0] == 0
    assert "Снова дожимать" in page

    page = client.post("/clients/c1/nudges-on", follow_redirects=True).data.decode()

    assert "Дожим снова включён" in page
    assert _execute(db, "SELECT followup_blocked FROM conversation WHERE id = 'c1'")[0][0] == 0


def test_unknown_client_cannot_be_switched(client: Any) -> None:
    page = client.post("/clients/nope/nudges-off", follow_redirects=True).data.decode()
    assert "Такого клиента нет" in page


def test_a_step_due_at_night_is_shown_for_the_morning(sandbox: Any) -> None:
    """Срок на ночь — в карточке утро: бот ночью не пишет, а переносит."""
    from zoneinfo import ZoneInfo

    from crm.botdb import BotData

    zone = ZoneInfo("Asia/Almaty")
    night = (datetime.now(tz=zone) + timedelta(days=1)).replace(hour=23, minute=40, second=0, microsecond=0)
    _task(sandbox.bot_db, "c1", "fu_value", "pending", night)

    plan = BotData(sandbox.bot_db, tz="Asia/Almaty").nudge_plan("c1", quiet=(21, 9))

    shown = plan.pending[0].at
    assert (shown.hour, shown.minute) == (9, 0)
    assert shown.date() == (night + timedelta(days=1)).date()
