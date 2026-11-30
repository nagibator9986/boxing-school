"""Касания «Возврата клиентов» в CRM: вкладка, «больше не писать», выключатель, сроки и тексты.

Владелец 26.11.2026: не ответил на дожим — во вкладку «Возврат клиентов», и бот пишет снова
через месяц, три и полгода; первое сообщение из списка пишет менеджер сама. Номера и
имена вымышленные.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import yaml

from app.admin.admin_store import AdminStore
from tests import test_crm as _crm
from tests.test_crm import form_fields

sandbox = _crm.sandbox
client = _crm.client

DAY = timedelta(days=1)


def _ts(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")


def _contact(cfg: Any, chat_id: str, *, status: str = "winback", **values: Any) -> str:
    contact_id = uuid4().hex
    now = datetime.now(tz=UTC)
    columns = {
        "id": contact_id, "chat_id": chat_id, "channel": "whatsapp", "segment": "after_nudges", "status": status,
        "check_required": 0, "created_at": _ts(now), "updated_at": _ts(now), "parent_name": "Айгерим", **values,
    }
    with closing(sqlite3.connect(cfg.bot_db)) as conn, conn:
        conn.execute(
            f"INSERT INTO campaign_contact ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
            list(columns.values()),
        )
    return contact_id


def _status(cfg: Any, contact_id: str) -> tuple[str, str | None]:
    with closing(sqlite3.connect(cfg.bot_db)) as conn, conn:
        return conn.execute("SELECT status, status_reason FROM campaign_contact WHERE id = ?", (contact_id,)).fetchone()


def _group(page: str, key: str) -> str:
    """Группа списка: от её заголовка до следующего (пустые группы на странице не показываются)."""
    start = page.index(f'id="{key}"')
    rest = [page.find(f'id="{other}"', start + 1) for other in ("write", "check", "waiting", "answered", "closed")]
    rest = [index for index in rest if index > start]
    return page[start:min(rest)] if rest else page[start:]


def _raw(cfg: Any, name: str) -> Any:
    return yaml.safe_load((cfg.kb_dir / name).read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# Вкладка «Касания»
# --------------------------------------------------------------------------- #
def test_the_touches_tab_shows_who_waits_and_when(client: Any, sandbox: Any) -> None:
    now = datetime.now(tz=UTC)
    _contact(sandbox, "77015550941", winback_since=_ts(now - 40 * DAY), winback_step=1,
             winback_last_at=_ts(now - 10 * DAY), status_reason="Касание 1 из 3 ушло", started_by="nudges",
             summary="Писал боту: ребёнку 8 лет. На дожим не ответил.")
    _contact(sandbox, "77015550942", winback_since=_ts(now - 31 * DAY), winback_step=0, started_by="manager",
             segment="faded")
    _contact(sandbox, "77015550943", status="sent", sent_at=_ts(now - DAY), segment="faded")

    # Две вкладки (30.11): старые чаты — отдельно, собранные ботом после дожима — отдельно.
    page = client.get("/campaign/").get_data(as_text=True)
    waiting = _group(page, "waiting")
    assert "Старые чаты (2)" in page and "После дожима бота (1)" in page
    assert "77015550942" in waiting and "77015550943" in waiting and "77015550941" not in page
    assert "касание 0 из 3" in waiting and "первое сообщение — администратор" in waiting and "пора" in waiting

    nudges = client.get("/campaign/?view=nudges").get_data(as_text=True)
    waiting = _group(nudges, "waiting")
    assert 'id="write"' not in nudges and "Никого" not in nudges, "пустые группы не показываются"
    assert "77015550941" in waiting and "77015550942" not in nudges
    assert "касание 1 из 3" in waiting and "Не ответил на дожим бота" in waiting
    # Открыть чат можно и с тем, кто ждёт касания, — без заготовки: круг уже идёт.
    assert "send?phone=77015550941" in waiting and "send?phone=77015550941&amp;text=" not in waiting


def test_stop_writing_ends_the_touches(client: Any, sandbox: Any) -> None:
    now = datetime.now(tz=UTC)
    contact = _contact(sandbox, "77015550944", winback_since=_ts(now - 40 * DAY), winback_step=1)

    page = client.post(f"/campaign/{contact}/stop", data={"back": "list"},
                       follow_redirects=True).get_data(as_text=True)

    assert "Больше не пишем" in page
    status, reason = _status(sandbox, contact)
    assert status == "excluded" and "решение администратора" in reason
    page = client.post(f"/campaign/{contact}/stop", follow_redirects=True).get_data(as_text=True)
    assert "Остановить нечего" in page


def test_the_contact_card_shows_the_touches_and_the_write_button(client: Any, sandbox: Any) -> None:
    now = datetime.now(tz=UTC)
    contact = _contact(sandbox, "77015550945", winback_since=_ts(now - 40 * DAY), winback_step=1,
                       winback_last_at=_ts(now - 10 * DAY), started_by="nudges")

    page = client.get(f"/campaign/{contact}").get_data(as_text=True)

    assert "Касания" in page and "Ушло 1 из 3" in page and "Следующее" in page
    assert "Написать самой в WhatsApp" in page and "send?phone=77015550945" in page
    assert "не ответил на дожим" in page and "Первого сообщения рассылки не было" in page
    assert "Больше не писать" in page


def test_the_second_switch_lets_the_bot_lead_or_not(client: Any, sandbox: Any) -> None:
    page = client.get("/campaign/").get_data(as_text=True)
    assert "Бот сам ведёт возврат" in page and "Рассылка первых сообщений" in page

    page = client.post("/campaign/switch", data={"which": "winback", "state": "off"},
                       follow_redirects=True).get_data(as_text=True)

    assert "больше не пишет сам" in page
    store = AdminStore(sandbox.admin_db)
    try:
        assert store.get("winback_enabled") == "off"
        assert store.get("campaign_enabled") in (None, "off"), "рассылку первых сообщений не трогает"
    finally:
        store.close()


def test_touches_that_wait_for_a_switched_off_bot_are_shown(client: Any, sandbox: Any) -> None:
    now = datetime.now(tz=UTC)
    _contact(sandbox, "77015550946", winback_since=_ts(now - 31 * DAY), winback_step=0)
    store = AdminStore(sandbox.admin_db)
    try:
        store.set("bot_enabled", "on")
        store.set("winback_enabled", "off")
    finally:
        store.close()

    page = client.get("/campaign/").get_data(as_text=True)

    assert "Касаний, которым пора уйти: 1" in page and "выключен" in page


def test_the_setting_is_on_the_settings_page(client: Any) -> None:
    page = client.get("/settings/").get_data(as_text=True)
    assert "Бот сам ведёт «Возврат клиентов»" in page


def test_sent_today_counts_touches(sandbox: Any) -> None:
    from crm.campaign_store import CampaignStore

    now = datetime.now(tz=UTC)
    _contact(sandbox, "77015550947", winback_since=_ts(now - 40 * DAY), winback_step=1, winback_last_at=_ts(now))

    funnel = CampaignStore(sandbox.bot_db).funnel(since=now - timedelta(hours=1))

    assert funnel.sent_today == 1 and funnel.last_sent_at is not None


# --------------------------------------------------------------------------- #
# Сроки и тексты касаний — в «Правилах бота», под дожимом
# --------------------------------------------------------------------------- #
def test_the_rules_page_shows_the_touches(client: Any) -> None:
    page = client.get("/kb/policies").data.decode()

    assert "касания через месяц, три и полгода" in page
    for number in (1, 2, 3):
        assert f"wb::{number}::days" in page and f"wb::{number}::text_kk" in page
    assert "через 30 дней" in page and "через 180 дней" in page


def test_touch_days_and_texts_are_saved(client: Any, sandbox: Any) -> None:
    fields = form_fields(client.get("/kb/policies").data.decode())
    fields["wb::2::days"] = "60"
    fields["wb::1::text_ru"] = "Здравствуйте!\r\nНапомню о себе. Записать?"
    fields["wb::wait_hours"] = "48"

    page = client.post("/kb/policies", data=fields, follow_redirects=True).data.decode()

    assert "Правила сохранены" in page, page[:1500]
    campaign = _raw(sandbox, "policies.yaml")["campaign"]
    assert campaign["winback_days"] == [30, 60, 180] and campaign["winback_wait_hours"] == 48
    assert _raw(sandbox, "i18n.yaml")["strings"]["campaign.winback_1"]["ru"] == "Здравствуйте!\nНапомню о себе. Записать?"


def test_a_touch_that_goes_before_the_previous_is_refused(client: Any, sandbox: Any) -> None:
    before = (sandbox.kb_dir / "policies.yaml").read_bytes()
    fields = form_fields(client.get("/kb/policies").data.decode())
    fields["wb::3::days"] = "60"

    page = client.post("/kb/policies", data=fields, follow_redirects=True).data.decode()

    assert "по возрастанию" in page and "Правила сохранены" not in page
    assert (sandbox.kb_dir / "policies.yaml").read_bytes() == before


def test_saving_unchanged_rules_does_not_rewrite_the_touch_settings(client: Any, sandbox: Any) -> None:
    texts_before = (sandbox.kb_dir / "i18n.yaml").read_bytes()
    campaign_before = _raw(sandbox, "policies.yaml")["campaign"]
    fields = form_fields(client.get("/kb/policies").data.decode())

    page = client.post("/kb/policies", data=fields, follow_redirects=True).data.decode()

    assert "Правила сохранены" in page
    assert (sandbox.kb_dir / "i18n.yaml").read_bytes() == texts_before
    assert _raw(sandbox, "policies.yaml")["campaign"] == campaign_before


def test_an_unchanged_save_does_not_write_the_defaults_into_the_file(client: Any, sandbox: Any) -> None:
    """Файл без сроков касаний (как до 26.11.2026) после сохранения без правок их и не получает.

    Иначе значение по умолчанию стало бы «правкой владельца», и выпуск, поменявший срок,
    уже не довёз бы его до бота.
    """
    path = sandbox.kb_dir / "policies.yaml"
    text = path.read_text(encoding="utf-8")
    trimmed = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("winback_days:", "winback_wait_hours:")))
    path.write_text(trimmed + "\n", encoding="utf-8")
    shown = client.get("/kb/policies").data.decode()
    assert "Касаний сейчас нет" in shown and 'placeholder="30"' in shown
    fields = form_fields(shown)
    assert fields["wb::1::days"] == ""

    page = client.post("/kb/policies", data=fields, follow_redirects=True).data.decode()

    assert "Правила сохранены" in page, page[:1500]
    campaign = _raw(sandbox, "policies.yaml")["campaign"]
    assert "winback_days" not in campaign and "winback_wait_hours" not in campaign

    # Владелец вписывает сроки — касания появляются.
    fields = form_fields(client.get("/kb/policies").data.decode())
    fields.update({"wb::1::days": "30", "wb::2::days": "90", "wb::3::days": "180"})
    page = client.post("/kb/policies", data=fields, follow_redirects=True).data.decode()
    assert "Правила сохранены" in page, page[:1500]
    assert _raw(sandbox, "policies.yaml")["campaign"]["winback_days"] == [30, 90, 180]


def test_clearing_the_last_touch_switches_it_off(client: Any, sandbox: Any) -> None:
    fields = form_fields(client.get("/kb/policies").data.decode())
    fields["wb::3::days"] = ""

    page = client.post("/kb/policies", data=fields, follow_redirects=True).data.decode()

    assert "Правила сохранены" in page, page[:1500]
    assert _raw(sandbox, "policies.yaml")["campaign"]["winback_days"] == [30, 90]
    # Строка осталась — касание можно вернуть, вписав срок.
    fields = form_fields(client.get("/kb/policies").data.decode())
    assert fields["wb::3::days"] == ""
    fields["wb::3::days"] = "180"
    client.post("/kb/policies", data=fields, follow_redirects=True)
    assert _raw(sandbox, "policies.yaml")["campaign"]["winback_days"] == [30, 90, 180]


def test_the_client_card_says_the_client_is_in_the_return_list(client: Any, sandbox: Any) -> None:
    now = datetime.now(tz=UTC)
    with closing(sqlite3.connect(sandbox.bot_db)) as conn, conn:
        conn.execute(
            "INSERT INTO conversation (id, conv_key, channel_id, chat_type, chat_id, lang, lang_locked, state,"
            " msg_in_count, msg_out_count, bot_miss_count, followup_stage, followup_blocked, created_at, updated_at)"
            " VALUES ('w1', 'wa:whatsapp:77015550948', 'wa', 'whatsapp', '77015550948', 'ru', 0, 'active', 1, 1, 0,"
            " 0, 0, ?, ?)",
            (_ts(now), _ts(now)),
        )
    contact = _contact(sandbox, "77015550948", winback_since=_ts(now - 10 * DAY), winback_step=0,
                       conversation_id="w1")

    page = client.get("/clients/w1").get_data(as_text=True)

    assert "«Возврате клиентов»" in page and f"/campaign/{contact}" in page
    from zoneinfo import ZoneInfo

    expected = (now + 20 * DAY).astimezone(ZoneInfo(sandbox.timezone)).strftime("%d.%m.%Y")
    assert "Ждёт касания" in page and expected in page


def test_do_not_write_from_the_list_and_bring_back(client: Any, sandbox: Any) -> None:
    """«Не писать» прямо из «Написать» (уже занимается, отказался по телефону) и «Вернуть»."""
    contact = _contact(sandbox, "77015550949", status="needs_check", segment="faded")

    client.post(f"/campaign/{contact}/stop", data={"back": "list"})
    assert _status(sandbox, contact)[0] == "excluded"
    page = client.get("/campaign/").get_data(as_text=True)
    assert "+7 701 555 09 49" in page[page.index('id="closed"'):]

    client.post(f"/campaign/{contact}/restore", data={"back": "list"})
    assert _status(sandbox, contact)[0] == "ready", "«Вернуть в «Написать»» — статус снова по данным"


def test_every_client_in_the_list_has_a_whatsapp_button(client: Any, sandbox: Any) -> None:
    """Владелец 30.11.2026: кнопка WhatsApp — у всех; но «Написать» — только те, кто не отвечал.

    «Проверить исход» (дошёл до пробного или счёта — мог уже оплатить) — отдельно, свёрнутой
    группой «под вопросом»: без готового текста, с итогом переписки и отметками исхода.
    """
    write = _contact(sandbox, "77015550950", status="ready", segment="faded")
    check = _contact(sandbox, "77015550951", status="needs_check", segment="booked_unknown",
                     summary="Записались на пробное, пришли ли — неизвестно", check_note="Сверить исход с бухгалтером",
                     obstacle="Уезжали на каникулы")
    _contact(sandbox, "77015550952", status="replied", segment="faded", approved_text="Здравствуйте!")
    _contact(sandbox, "77015550953", status="excluded", segment="current_client", status_reason="Уже занимается")

    page = client.get("/campaign/").get_data(as_text=True)
    writing = _group(page, "write")
    questioned = _group(page, "check")

    assert "send?phone=77015550950&amp;text=" in writing and "77015550951" not in writing
    assert 'href="https://web.whatsapp.com/send?phone=77015550951"' in questioned and "&amp;text=" not in questioned
    assert "Сверить исход с бухгалтером" in questioned and "Уезжали на каникулы" in questioned
    assert "Отметить исход" in questioned and "Был, не купил" in questioned
    for key, phone in (("answered", "77015550952"), ("closed", "77015550953")):
        section = page[page.index(f'id="{key}"'):]
        assert f'href="https://web.whatsapp.com/send?phone={phone}"' in section, key
    # Счётчик «написать» — без тех, кто под вопросом.
    assert "Написать (1)" in page and "Пока не писать (1)" in page

    # Отметка исхода из группы «под вопросом»: «был, не купил» — в «Написать» с текстом «после пробного».
    client.post(f"/campaign/{check}/outcome", data={"outcome": "came", "back": "list"})
    with closing(sqlite3.connect(sandbox.bot_db)) as conn, conn:
        assert conn.execute("SELECT status, segment FROM campaign_contact WHERE id = ?", (check,)).fetchone() == (
            "ready", "after_trial")
    page = client.get("/campaign/").get_data(as_text=True)
    assert "77015550951" in _group(page, "write")
    assert write


def test_the_card_of_any_client_opens_the_chat(client: Any, sandbox: Any) -> None:
    contact = _contact(sandbox, "77015550954", status="replied", segment="faded", approved_text="Здравствуйте!",
                       sent_at=_ts(datetime.now(tz=UTC) - DAY), started_by="manager")

    page = client.get(f"/campaign/{contact}").get_data(as_text=True)

    assert "Открыть чат в WhatsApp Web" in page and "send?phone=77015550954" in page
    assert "Написать самой" not in page


def test_do_not_write_survives_a_new_upload_of_the_file(client: Any, sandbox: Any) -> None:
    """«Не писать» — решение человека: повторная загрузка Excel его не отменяет."""
    from tests.test_campaign import _row, _upload

    _upload(client, [_row("77015550955", "После пробного / бесплатного курса")])
    with closing(sqlite3.connect(sandbox.bot_db)) as conn, conn:
        contact = conn.execute("SELECT id FROM campaign_contact WHERE chat_id = '77015550955'").fetchone()[0]
    assert _status(sandbox, contact)[0] == "ready"

    client.post(f"/campaign/{contact}/stop", data={"back": "list"})
    _upload(client, [_row("77015550955", "После пробного / бесплатного курса")])

    assert _status(sandbox, contact)[0] == "excluded"
    page = client.get(f"/campaign/{contact}").get_data(as_text=True)
    assert "«Не писать»" in page
