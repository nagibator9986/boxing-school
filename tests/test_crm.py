"""CRM: правки базы знаний, настройки и мониторинг.

Главное, что проверяется здесь, — не «страница открылась», а два свойства, ради
которых CRM вообще существует:

* **невалидная правка не доезжает до бота**: файл откатывается целиком, а бот
  продолжает отвечать по прежней версии;
* **валидная правка доезжает без перезапуска**: наблюдатель за каталогом
  подменяет снимок, а настройки владельца попадают в инструкцию модели.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone
from dataclasses import replace
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from app.admin.admin_store import AdminStore
from app.admin.runtime_settings import RuntimeSettings, load_runtime_settings
from app.core.kb_watch import KBWatcher
from app.kb import loader as kb_loader
from app.storage.models import Base
from crm.app import create_app
from crm.config import CrmConfig
from crm.kbio import KBEditError, KBEditor

ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------- #
# Песочница: своя копия базы знаний, своя база диалогов
# --------------------------------------------------------------------------- #
@pytest.fixture
def sandbox(tmp_path: Path) -> CrmConfig:
    """Полная копия рабочих данных во временном каталоге.

    Тесты правят базу знаний по-настоящему — на копии, а не на рабочем каталоге:
    иначе один упавший тест испортил бы данные живого бота.
    """
    shutil.copytree(ROOT / "kb", tmp_path / "kb")
    shutil.copytree(ROOT / "media", tmp_path / "media")

    bot_db = tmp_path / "bot.db"
    engine = sa.create_engine(f"sqlite:///{bot_db}")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO conversation (id, conv_key, channel_id, chat_type, chat_id,"
                " contact_name, lang, lang_locked, state, msg_in_count, msg_out_count,"
                " bot_miss_count, followup_stage, followup_blocked, created_at, updated_at,"
                " first_inbound_at, last_inbound_at)"
                " VALUES ('c1', 'wa:whatsapp:7700', 'wa', 'whatsapp', '7700', 'Гульнара', 'ru',"
                " 0, 'new', 3, 3, 0, 0, 0, '2026-08-18 10:00:00', '2026-08-18 10:00:00',"
                " '2026-08-18 10:00:00', '2026-08-18 10:05:00')"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO message (id, conversation_id, direction, author, msg_type,"
                " text_raw, status, created_at)"
                " VALUES ('m1', 'c1', 'in', 'client', 'text', 'Сколько стоит?', 'inbound',"
                " '2026-08-18 10:00:00')"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO lead (id, conversation_id, created_at, updated_at, channel,"
                " child_name, child_age, child_gender, phone_source, status, escalation,"
                " messages_count)"
                " VALUES ('l1', 'c1', '2026-08-18 10:05:00', '2026-08-18 10:05:00', 'whatsapp',"
                " 'Алия', 8, 'female', 'none', 'trial_booked', 0, 4)"
            )
        )
        # Ответ бота лежит в очереди отправки, а не в message: отправкой
        # занимается воркер. Без этой строки проверка не увидела бы, что
        # оператору показывают только половину разговора.
        conn.execute(
            sa.text(
                "INSERT INTO outbox_message (id, conversation_id, crm_message_id, payload,"
                " state, attempts, created_at, updated_at)"
                " VALUES ('o1', 'c1', 'o1', :payload, 'sent', 1,"
                " '2026-08-18 10:01:00', '2026-08-18 10:01:00')"
            ),
            {
                "payload": '{"kind": "bot_reply", "text": "Абонемент в Костанае — 25 000 тенге.",'
                ' "artifact_id": null}'
            },
        )
        conn.execute(
            sa.text(
                "INSERT INTO escalation_state (conversation_id, paused, escalation_count,"
                " resume_policy) VALUES ('c1', 0, 0, 'timeout')"
            )
        )
    engine.dispose()

    return CrmConfig(
        root=tmp_path,
        kb_dir=tmp_path / "kb",
        media_dir=tmp_path / "media",
        schema_version=1,
        admin_db=tmp_path / "admin.db",
        state_db=tmp_path / "state.db",
        bot_db=bot_db,
        password="Azamat65",
        timezone="Asia/Almaty",
        secret_key="test-secret",
    )


@pytest.fixture
def client(sandbox: CrmConfig):
    """Вошедший в CRM клиент."""
    app = create_app(sandbox)
    app.config["TESTING"] = True
    web = app.test_client()
    web.post("/login", data={"password": sandbox.password})
    return web


@pytest.fixture
def editor(sandbox: CrmConfig) -> KBEditor:
    """Редактор базы знаний песочницы."""
    return KBEditor(
        sandbox.kb_dir, media_dir=sandbox.media_dir, schema_version=sandbox.schema_version
    )


class _Form(HTMLParser):
    """Достаёт поля формы из отданной страницы — так же, как их отправит браузер.

    Множественные поля (галочки дней, списки материалов с ``multiple``) собираются
    в список, а не затираются последним значением. Это не педантизм: пока парсер
    оставлял от списка одно значение, проверка «сохранили без изменений» не
    замечала, что зал теряет привязанные видео и отметки пробелов.
    """

    def __init__(self) -> None:
        super().__init__()
        self.data: dict[str, Any] = {}
        self._select: str | None = None
        self._multiple = False
        self._textarea: str | None = None

    def _add(self, name: str, value: str, *, multiple: bool) -> None:
        """Кладёт значение: списком, если поле допускает несколько значений."""
        if not multiple:
            self.data[name] = value
            return
        current = self.data.get(name)
        if isinstance(current, list):
            current.append(value)
        else:
            self.data[name] = [value]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key: (value or "") for key, value in attrs}
        name = attributes.get("name")
        if tag == "input" and name:
            kind = attributes.get("type", "text")
            if kind == "checkbox":
                # Невыбранную галочку браузер не отправляет вовсе.
                if "checked" in attributes:
                    self._add(name, attributes.get("value", "on"), multiple=True)
            elif kind != "file":
                self.data[name] = attributes.get("value", "")
        elif tag == "select" and name:
            self._select = name
            self._multiple = "multiple" in attributes
            if not self._multiple:
                self.data.setdefault(name, "")
        elif tag == "option" and self._select and "selected" in attributes:
            self._add(self._select, attributes.get("value", ""), multiple=self._multiple)
        elif tag == "textarea" and name:
            self._textarea = name
            self.data.setdefault(name, "")

    def handle_endtag(self, tag: str) -> None:
        if tag == "select":
            self._select = None
            self._multiple = False
        if tag == "textarea":
            self._textarea = None

    def handle_data(self, data: str) -> None:
        if self._textarea:
            self.data[self._textarea] = data


def form_fields(html: str) -> dict[str, Any]:
    """Поля формы страницы в виде, готовом к отправке."""
    parser = _Form()
    parser.feed(html)
    return parser.data


# --------------------------------------------------------------------------- #
# Доступ
# --------------------------------------------------------------------------- #
def test_anonymous_redirected(sandbox: CrmConfig) -> None:
    """Без входа не показывается ничего, включая данные клиентов."""
    web = create_app(sandbox).test_client()
    for url in ("/", "/clients/", "/leads/", "/kb/pricing", "/settings/"):
        response = web.get(url)
        assert response.status_code == 302, url
        assert "/login" in response.headers["Location"]


def test_wrong_password_rejected(sandbox: CrmConfig) -> None:
    """Чужой пароль не пускает."""
    web = create_app(sandbox).test_client()
    response = web.post("/login", data={"password": "Azamat64"}, follow_redirects=True)
    assert "не подошёл" in response.data.decode()
    assert web.get("/").status_code == 302


def test_bruteforce_locked(sandbox: CrmConfig) -> None:
    """Перебор пароля упирается в паузу, а не продолжается бесконечно."""
    import crm.app as crm_app

    crm_app._ATTEMPTS.clear()
    web = create_app(sandbox).test_client()
    for _ in range(8):
        web.post("/login", data={"password": "нет"})
    response = web.post("/login", data={"password": "нет"})
    assert response.status_code == 429
    crm_app._ATTEMPTS.clear()


def test_pages_render(client: Any) -> None:
    """Все разделы открываются."""
    for url in (
        "/", "/gaps", "/clients/", "/leads/", "/kb/gyms/", "/kb/gyms/schedule",
        "/kb/pricing", "/kb/faq", "/kb/media", "/kb/policies", "/kb/texts",
        "/kb/lexicon", "/kb/backups", "/kb/raw/gyms.yaml", "/settings/", "/settings/admins",
    ):
        assert client.get(url).status_code == 200, url


# --------------------------------------------------------------------------- #
# Клиенты и заявки
# --------------------------------------------------------------------------- #
def test_ignored_numbers_are_saved_from_the_settings_page(client: Any, sandbox: CrmConfig) -> None:
    """Список номеров без ответа владелец ведёт сам, без передеплоя.

    Настоящие номера тренеров в репозиторий не попадают: они личные и живут
    только в настройках на диске.
    """
    from app.admin.admin_store import AdminStore

    page = client.get("/settings/").get_data(as_text=True)
    assert "Номера без ответа бота" in page

    fields = form_fields(page)
    fields["ignored_numbers"] = "+7 777 000 00 01, 8 708 111 2233"
    client.post("/settings/", data=fields, follow_redirects=True)

    store = AdminStore(sandbox.admin_db)
    assert store.get("ignored_numbers") == "+7 777 000 00 01, 8 708 111 2233"


def test_dashboard_shows_stuck_deliveries(sandbox: CrmConfig, client: Any) -> None:
    """Обзор называет поломку прямо: сообщения не ушли клиентам.

    До этого владелец узнавал о неисправности, только спросив меня: в интерфейсе
    неработающая служба выглядела точно так же, как исправная. Признак взят из
    данных, а не из настроек: очередь честнее любой конфигурации.
    """
    import sqlalchemy as sa

    stale = (datetime.now(tz=timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    engine = sa.create_engine(f"sqlite:///{sandbox.bot_db}")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO outbox_message (id, crm_message_id, payload, state, attempts,"
                " created_at, updated_at) VALUES ('stuck1', 'stuck1', '{}', 'pending', 0,"
                " :stamp, :stamp)"
            ),
            {"stamp": stale},
        )
    engine.dispose()

    page = client.get("/").get_data(as_text=True)

    assert "Служба работает не полностью" in page
    assert "Не отправлено сообщений: 1" in page


def test_operator_reply_from_the_card(client: Any, sandbox: CrmConfig) -> None:
    """Кнопка «Отправить клиенту» кладёт сообщение в очередь и глушит бота.

    Диалог в песочнице заведён со старым коротким идентификатором, поэтому
    проверяется именно отказ по нему: отправка без разбираемого идентификатора
    была бы молча пропущена отправщиком.
    """
    page = client.get("/clients/c1").get_data(as_text=True)
    assert "Отправить клиенту" in page

    answer = client.post(
        "/clients/c1/reply",
        data={"text": "Здравствуйте! Ждём вас в среду в 17:30."},
        follow_redirects=True,
    ).get_data(as_text=True)

    assert "идентификатор" in answer


def test_reply_form_hidden_for_telegram(sandbox: CrmConfig, tmp_path: Path) -> None:
    """В Telegram отсюда писать нельзя — форму показывать незачем."""
    import sqlalchemy as sa

    engine = sa.create_engine(f"sqlite:///{sandbox.bot_db}")
    with engine.begin() as conn:
        conn.execute(sa.text("UPDATE conversation SET chat_type = 'telegram'"))
    engine.dispose()

    app = create_app(sandbox)
    app.config.update(TESTING=True)
    with app.test_client() as http:
        http.post("/login", data={"password": sandbox.password}, follow_redirects=True)
        page = http.get("/clients/c1").get_data(as_text=True)

    assert "Отправить клиенту" not in page
    assert "только в WhatsApp и Instagram" in page


def test_missing_bot_db_is_announced(sandbox: CrmConfig, tmp_path: Path) -> None:
    """Пустые списки без объяснения — это то, что владелец видел месяц.

    Когда файла базы нет, выборки честно возвращают пустоту, и «Заявок нет»
    выглядит как «клиенты не пишут». Причина обязана быть на экране.
    """
    broken = replace(sandbox, bot_db=tmp_path / "нет-такого.db")
    app = create_app(broken)
    app.config.update(TESTING=True)
    with app.test_client() as http:
        http.post("/login", data={"password": broken.password}, follow_redirects=True)
        page = http.get("/leads/").get_data(as_text=True)

    assert "База диалогов не найдена" in page
    assert "нет-такого.db" in page


def test_present_bot_db_is_not_announced(client: Any) -> None:
    """На рабочей базе предупреждения быть не должно — иначе оно ничего не значит."""
    page = client.get("/crm/leads").get_data(as_text=True)

    assert "База диалогов не найдена" not in page


def test_client_list_shows_channel(client: Any) -> None:
    """В списке клиентов виден канал, из которого написал человек."""
    body = client.get("/clients/").data.decode()
    assert "Гульнара" in body
    assert "WhatsApp" in body


def test_dialog_and_lead_visible(client: Any) -> None:
    """В карточке клиента видны переписка и заявка."""
    body = client.get("/clients/c1").data.decode()
    assert "Сколько стоит?" in body
    assert "Алия" in body


def test_dialog_shows_bot_answers(client: Any) -> None:
    """В переписке видно и вопрос клиента, и ответ бота.

    Реплики хранятся в разных таблицах: входящие в ``message``, ответы бота в
    очереди отправки. Пока CRM читала одну, оператор видел вопросы без ответов —
    по такой ленте невозможно понять, что в диалоге вообще произошло.
    """
    body = client.get("/clients/c1").data.decode()
    assert "Сколько стоит?" in body
    assert "Абонемент в Костанае — 25 000 тенге." in body
    assert body.index("Сколько стоит?") < body.index("Абонемент в Костанае")


def test_leads_export_csv(client: Any) -> None:
    """Заявки выгружаются в CSV, пригодный для Excel."""
    response = client.get("/leads/export.csv")
    assert response.status_code == 200
    text = response.data.decode("utf-8")
    assert text.startswith("﻿"), "без BOM Excel покажет кириллицу иероглифами"
    assert "Алия" in text


def test_pause_and_resume(client: Any, sandbox: CrmConfig) -> None:
    """Пауза бота ставится и снимается — в базе и в быстром ключе состояния."""
    import sqlite3

    client.post("/clients/c1/pause", data={"minutes": "30"})
    with sqlite3.connect(sandbox.bot_db) as conn:
        assert conn.execute("SELECT paused FROM escalation_state WHERE conversation_id='c1'").fetchone()[0] == 1

    client.post("/clients/c1/resume")
    with sqlite3.connect(sandbox.bot_db) as conn:
        row = conn.execute(
            "SELECT paused, paused_until, operator_last_seen_at FROM escalation_state WHERE conversation_id='c1'"
        ).fetchone()
    assert row[0] == 0 and row[1] is None
    # Вернуть бота — действие человека: вопрос, переданный администратору, закрыт
    # (диалог 15.10.2026: иначе бот писал «Администратор уже в курсе»).
    assert row[2] is not None


# --------------------------------------------------------------------------- #
# Правка базы знаний
# --------------------------------------------------------------------------- #
def test_gym_form_roundtrip_keeps_data(client: Any, editor: KBEditor) -> None:
    """Открыть зал и сохранить без изменений — данные не теряются.

    Форма собирает зал заново, поэтому забытое в шаблоне поле молча исчезло бы
    из базы знаний. Проверяем именно это.
    """
    before = editor.load("gyms.yaml")["gyms"][0]
    page = client.get("/kb/gyms/ksk_kairbekova_334").data.decode()
    fields = form_fields(page)
    client.post("/kb/gyms/ksk_kairbekova_334", data=fields, follow_redirects=True)

    after = editor.load("gyms.yaml")["gyms"][0]
    for key in ("id", "scope", "settlement", "map_url", "district_aliases", "is_head"):
        assert after.get(key) == before.get(key), key
    assert after["title"]["ru"] == before["title"]["ru"]
    assert after["address"]["ru"] == before["address"]["ru"]
    # Связи теряются тише всего: зал перестаёт отправлять видео маршрута, и
    # заметить это можно только в живом диалоге.
    assert after["media"] == before["media"]
    assert after["gap_refs"] == before["gap_refs"]
    assert len(after["schedule"]) == len(before["schedule"])
    assert [slot["days"] for slot in after["schedule"]] == [
        slot["days"] for slot in before["schedule"]
    ]
    assert [slot["time_start"] for slot in after["schedule"]] == [
        slot["time_start"] for slot in before["schedule"]
    ]


def test_gym_form_keeps_the_opening_date(client: Any, editor: KBEditor) -> None:
    """Дата «Работает с», поставленная в CRM, не стирается следующим сохранением зала."""
    fields = form_fields(client.get("/kb/gyms/kzhbi_gasheka_9_3").data.decode())
    fields["opens_on"] = "2026-12-01"
    client.post("/kb/gyms/kzhbi_gasheka_9_3", data=fields, follow_redirects=True)
    page = client.get("/kb/gyms/kzhbi_gasheka_9_3").data.decode()
    assert 'name="opens_on" value="2026-12-01"' in page, "даты нет в форме"
    client.post("/kb/gyms/kzhbi_gasheka_9_3", data=form_fields(page), follow_redirects=True)

    gym = next(item for item in editor.load("gyms.yaml")["gyms"] if item["id"] == "kzhbi_gasheka_9_3")
    assert str(gym.get("opens_on")) == "2026-12-01"


def test_gym_edit_reaches_bot(client: Any, editor: KBEditor, sandbox: CrmConfig) -> None:
    """Правка зала попадает к боту без перезапуска — через наблюдателя каталога."""
    snapshot, _ = kb_loader.load_sync(
        sandbox.kb_dir, media_dir=sandbox.media_dir, schema_version=1
    )
    kb_loader.swap(snapshot)
    watcher = KBWatcher(
        sandbox.kb_dir, media_dir=sandbox.media_dir, schema_version=1, min_interval_s=0
    )
    assert watcher.check() is None, "без правок перезагрузки быть не должно"

    page = client.get("/kb/gyms/plaza_szm_70").data.decode()
    fields = form_fields(page)
    fields["address_ru"] = "Проспект Аль-Фараби 70, второй этаж"
    client.post("/kb/gyms/plaza_szm_70", data=fields, follow_redirects=True)

    # В бою CRM и бот — разные процессы, и снимок бота правка не трогает. В тесте
    # процесс один, поэтому возвращаем боту его прежний снимок: иначе проверялось
    # бы то, что CRM обновила себя, а не то, что правка дошла до бота.
    kb_loader.swap(snapshot)
    result = watcher.check()
    assert result is not None and result.changed
    assert result.old_hash == snapshot.kb_hash
    gym = kb_loader.get_snapshot().gym("plaza_szm_70")
    assert gym is not None and "второй этаж" in (gym.address.ru or "")


def test_invalid_edit_rolled_back(editor: KBEditor, sandbox: CrmConfig) -> None:
    """Невалидная правка откатывается целиком, база остаётся рабочей."""
    before = (sandbox.kb_dir / "pricing.yaml").read_text(encoding="utf-8")
    document = editor.load("pricing.yaml")
    document["city_plans"]["standard"]["price"] = -1

    with pytest.raises(KBEditError) as info:
        editor.save({"pricing.yaml": document})

    assert info.value.errors, "ошибки обязаны быть перечислены, а не скрыты"
    assert (sandbox.kb_dir / "pricing.yaml").read_text(encoding="utf-8") == before
    editor.snapshot()  # база по-прежнему загружается


def test_broken_kb_does_not_break_bot(sandbox: CrmConfig) -> None:
    """Если базу знаний сломали руками, бот работает на прежнем снимке."""
    snapshot, _ = kb_loader.load_sync(
        sandbox.kb_dir, media_dir=sandbox.media_dir, schema_version=1
    )
    kb_loader.swap(snapshot)
    watcher = KBWatcher(
        sandbox.kb_dir, media_dir=sandbox.media_dir, schema_version=1, min_interval_s=0
    )

    (sandbox.kb_dir / "gyms.yaml").write_text("gyms: [", encoding="utf-8")
    assert watcher.check() is None
    assert watcher.last_error is not None
    assert kb_loader.get_snapshot().kb_hash == snapshot.kb_hash, "снимок не должен был смениться"


def test_comments_survive_edit(client: Any, sandbox: CrmConfig) -> None:
    """Комментарии в YAML переживают сохранение из CRM.

    В ``pricing.yaml`` комментариями объяснены решения — почему оговорка звучит
    до продажи, что означает конфликт C-4. Стирать их при каждой правке значило
    бы медленно уничтожать знание о системе.
    """
    page = client.get("/kb/pricing").data.decode()
    fields = form_fields(page)
    client.post("/kb/pricing", data=fields, follow_redirects=True)
    text = (sandbox.kb_dir / "pricing.yaml").read_text(encoding="utf-8")
    assert "КОНФЛИКТ C-4" in text
    assert text.count("#") > 30


def test_faq_create_and_delete(client: Any, editor: KBEditor) -> None:
    """Вопрос добавляется и удаляется."""
    client.post(
        "/kb/faq/new",
        data={
            "form_complete": "1",
            "id": "test_question",
            "topic": "trial",
            "scope": "any",
            "answer_ru": "Да, конечно.",
            "answer_kk": "Иә, әрине.",
            "variants_ru": "а можно?\nразрешено?",
            "source": "owner_confirmed",
            "escalate_if_empty": "1",
        },
        follow_redirects=True,
    )
    ids = [entry["id"] for entry in editor.load("faq.yaml")["entries"]]
    assert "test_question" in ids

    client.post("/kb/faq/test_question/delete", follow_redirects=True)
    ids = [entry["id"] for entry in editor.load("faq.yaml")["entries"]]
    assert "test_question" not in ids


def test_schedule_paste(client: Any, editor: KBEditor) -> None:
    """Расписание, вставленное текстом из WhatsApp, разбирается и заменяет прежнее."""
    text = (
        "🥊 КИКБОКСИНГ\n"
        "Понедельник • Среда • Пятница\n"
        "🕘 09:00–10:30\n"
        "🕔 17:00–18:30\n"
    )
    client.post(
        "/kb/gyms/region_karabalyk/schedule-text", data={"text": text}, follow_redirects=True
    )
    gym = next(
        gym for gym in editor.load("gyms.yaml")["gyms"] if gym["id"] == "region_karabalyk"
    )
    assert len(gym["schedule"]) == 2
    assert gym["schedule"][0]["days"] == ["mon", "wed", "fri"]


def test_gym_save_keeps_slot_price_group_and_shift(client: Any, editor: KBEditor) -> None:
    """Сохранение зала в CRM не стирает цену, группу и смену строк расписания.

    До 07.11.2026 форма не несла этих полей: правка адреса КСК молча снимала особую цену
    20 000 ₸, а правка Плазы — группу «одно расписание» (Вт, Чт 19:00 и Сб 19:30).
    """
    def slots(gym_id: str) -> list[dict[str, Any]]:
        gym = next(gym for gym in editor.load("gyms.yaml")["gyms"] if gym["id"] == gym_id)
        return [dict(slot) for slot in gym["schedule"]]

    ksk_before, plaza_before = slots("ksk_kairbekova_334"), slots("plaza_szm_70")
    assert any(slot.get("price") for slot in ksk_before) and any(slot.get("group") for slot in plaza_before)
    assert any(slot.get("shift") == "second" for slot in plaza_before), "утро Плазы — вторая смена"

    for gym_id in ("ksk_kairbekova_334", "plaza_szm_70"):
        fields = form_fields(client.get(f"/kb/gyms/{gym_id}").data.decode())
        fields["address_ru"] = fields["address_ru"] + ", вход со двора"
        client.post(f"/kb/gyms/{gym_id}", data=fields, follow_redirects=True)

    def kept(rows: list[dict[str, Any]]) -> list[tuple]:
        # Смена по умолчанию — «any»: CRM пишет её явно, файл может и не писать.
        return [(row.get("price"), row.get("group"), row.get("shift") or "any") for row in rows]

    assert kept(slots("ksk_kairbekova_334")) == kept(ksk_before)
    assert kept(slots("plaza_szm_70")) == kept(plaza_before)

    # Группу можно поставить и снять в форме.
    fields = form_fields(client.get("/kb/gyms/plaza_szm_70").data.decode())
    evening = [index for index, slot in enumerate(plaza_before) if slot.get("group")]
    fields[f"slot-{evening[0]}-group"] = ""
    fields[f"slot-{evening[1]}-shift"] = "second"
    client.post("/kb/gyms/plaza_szm_70", data=fields, follow_redirects=True)
    after = slots("plaza_szm_70")
    assert "group" not in after[evening[0]]
    assert after[evening[1]]["group"] == "evening" and after[evening[1]]["shift"] == "second"


def test_self_signup_age_is_edited_in_crm(client: Any, editor: KBEditor) -> None:
    """Возраст самостоятельной записи (владелец 07.11.2026: «с 12 лет») правится на странице правил."""
    fields = form_fields(client.get("/kb/policies").data.decode())
    assert fields["audience_self_signup_age"] == "12"

    client.post("/kb/policies", data=fields, follow_redirects=True)
    assert editor.load("policies.yaml")["audience_self_signup_age"] == 12, "сохранение без правки порог не меняет"

    fields["audience_self_signup_age"] = "14"
    client.post("/kb/policies", data=fields, follow_redirects=True)
    assert editor.load("policies.yaml")["audience_self_signup_age"] == 14

    fields["audience_self_signup_age"] = "30"
    client.post("/kb/policies", data=fields, follow_redirects=True)
    assert editor.load("policies.yaml")["audience_self_signup_age"] == 14, "возраст вне 5–18 не принимается"


def test_schedule_paste_garbage_rejected(client: Any, editor: KBEditor) -> None:
    """Непонятый текст не стирает расписание молча."""
    before = next(
        gym for gym in editor.load("gyms.yaml")["gyms"] if gym["id"] == "ksk_kairbekova_334"
    )["schedule"]
    response = client.post(
        "/kb/gyms/ksk_kairbekova_334/schedule-text",
        data={"text": "завтра как обычно"},
        follow_redirects=True,
    )
    assert "не разобрано" in response.data.decode()
    after = next(
        gym for gym in editor.load("gyms.yaml")["gyms"] if gym["id"] == "ksk_kairbekova_334"
    )["schedule"]
    assert len(after) == len(before)


def test_backup_and_restore(client: Any, editor: KBEditor) -> None:
    """Откат возвращает базу знаний к состоянию до правки."""
    page = client.get("/kb/gyms/plaza_szm_70").data.decode()
    fields = form_fields(page)
    original = fields["title_ru"]
    fields["title_ru"] = "Изменённое название"
    client.post("/kb/gyms/plaza_szm_70", data=fields, follow_redirects=True)

    backups = editor.backups()
    assert backups, "копия обязана создаваться перед каждой правкой"
    client.post(f"/kb/backups/{backups[0].stamp}/restore", follow_redirects=True)

    gym = next(
        gym for gym in editor.load("gyms.yaml")["gyms"] if gym["id"] == "plaza_szm_70"
    )
    assert gym["title"]["ru"] == original


def test_media_toggle(client: Any, editor: KBEditor) -> None:
    """Материал выключается — и бот перестаёт его отправлять."""
    artifact = editor.load("media.yaml")["artifacts"][0]
    page = client.get(f"/kb/media/{artifact['id']}").data.decode()
    fields = form_fields(page)
    fields.pop("enabled", None)  # снятая галочка не отправляется браузером
    client.post(f"/kb/media/{artifact['id']}", data=fields, follow_redirects=True)
    assert editor.load("media.yaml")["artifacts"][0]["enabled"] is False


def test_texts_edit(client: Any, editor: KBEditor) -> None:
    """Готовая фраза меняется через интерфейс."""
    page = client.get("/kb/texts").data.decode()
    fields = form_fields(page)
    key = next(name for name in fields if name.startswith("s::") and name.endswith("::ru"))
    fields[key] = "Обновлённая фраза."
    client.post("/kb/texts", data=fields, follow_redirects=True)
    plain = key.split("::")[1]
    assert editor.load("i18n.yaml")["strings"][plain]["ru"] == "Обновлённая фраза."


# --------------------------------------------------------------------------- #
# Настройки доходят до бота
# --------------------------------------------------------------------------- #
def test_settings_saved_and_read_by_bot(client: Any, sandbox: CrmConfig) -> None:
    """Настройка из CRM читается тем же кодом, которым её читает бот."""
    client.post(
        "/settings/",
        data={"form_complete": "1", "quiet_hours": "22:00-08:00", "work_hours": "09:00-19:00"},
        follow_redirects=True,
    )
    runtime = load_runtime_settings(sandbox.admin_db)
    assert runtime.quiet_start == 22 and runtime.quiet_end == 8
    assert runtime.work_start == "09:00" and runtime.work_end == "19:00"
    # Выключенные галочки браузер не присылает — значит, они выключены.
    assert runtime.followup_enabled is False and runtime.lead_notify is False


def test_settings_reach_the_model(client: Any, sandbox: CrmConfig) -> None:
    """Часы работы и платность пробного попадают в инструкцию модели."""
    client.post(
        "/settings/",
        data={
            "form_complete": "1",
            "quiet_hours": "21:00-09:00",
            "work_hours": "11:00-21:00",
            "followup_enabled": "1",
        },
        follow_redirects=True,
    )
    block = load_runtime_settings(sandbox.admin_db).prompt_block()
    assert "с 11:00 до 21:00" in block
    assert "ПЕРВОЕ ЗАНЯТИЕ СЕЙЧАС ПЛАТНОЕ" in block, "галочка снята — модель обязана это знать"


def test_bad_time_range_rejected(client: Any, sandbox: CrmConfig) -> None:
    """Время в неверном формате не сохраняется."""
    response = client.post(
        "/settings/",
        data={"form_complete": "1", "quiet_hours": "вечером", "work_hours": "10:00-20:00"},
        follow_redirects=True,
    )
    assert "21:00-09:00" in response.data.decode()
    assert load_runtime_settings(sandbox.admin_db).quiet_start == 21


def test_settings_apply_to_followups(sandbox: CrmConfig) -> None:
    """Выключенные напоминания доходят до конфигурации, по которой работает воркер."""
    from app.config import Settings

    store = AdminStore(sandbox.admin_db)
    store.set("followup_enabled", "off")
    store.set("quiet_hours", "23:00-07:00")
    store.close()

    base = Settings(
        wazzup_api_key="x", wazzup_webhook_secret="y" * 24, gemini_api_key="z"
    )
    applied = load_runtime_settings(sandbox.admin_db).apply_to(base)
    assert applied.followup_enabled is False
    assert applied.followup_quiet_hours_start == 23
    assert applied.followup_quiet_hours_end == 7
    assert base.followup_enabled is True, "исходная конфигурация меняться не должна"


def test_admins_managed(client: Any, sandbox: CrmConfig) -> None:
    """Администратор добавляется, последнего снять нельзя."""
    client.post("/settings/admins", data={"telegram_id": "111", "title": "Азамат"})
    store = AdminStore(sandbox.admin_db)
    assert [admin.telegram_id for admin in store.admins()] == [111]

    client.post("/settings/admins", data={"action": "remove", "telegram_id": "111"})
    assert [admin.telegram_id for admin in store.admins()] == [111], "последний админ несменяем"

    client.post("/settings/admins", data={"telegram_id": "222"})
    client.post("/settings/admins", data={"action": "remove", "telegram_id": "111"})
    assert [admin.telegram_id for admin in store.admins()] == [222]
    store.close()


def test_runtime_defaults_survive_missing_db(tmp_path: Path) -> None:
    """Нет базы настроек — бот работает на значениях по умолчанию, а не падает."""
    runtime = load_runtime_settings(tmp_path / "нет-такого" / "admin.db")
    assert runtime == RuntimeSettings.defaults() or runtime.followup_enabled is True


def test_partial_post_does_not_wipe_gym(client: Any, editor: KBEditor) -> None:
    """Неполная форма отклоняется, а не стирает расписание и материалы.

    Так и случилось на живом стенде: запрос, в котором не было полей занятий,
    сохранился как «занятий нет» — расписание зала исчезло молча. Теперь форма
    подтверждает свою полноту скрытым полем, а без него правка не принимается.
    """
    before = next(
        gym for gym in editor.load("gyms.yaml")["gyms"] if gym["id"] == "center_kasymkhanova_10"
    )
    assert before["schedule"] and before["media"], "проверять нужно на заполненном зале"

    response = client.post(
        "/kb/gyms/center_kasymkhanova_10",
        data={"id": "center_kasymkhanova_10", "title_ru": "Центр", "address_ru": "Адрес"},
        follow_redirects=True,
    )
    assert "не полностью" in response.data.decode()

    after = next(
        gym for gym in editor.load("gyms.yaml")["gyms"] if gym["id"] == "center_kasymkhanova_10"
    )
    assert len(after["schedule"]) == len(before["schedule"])
    assert after["media"] == before["media"]


def test_healthz_open_and_honest(sandbox: CrmConfig) -> None:
    """Проверка живости отвечает без пароля и показывает версию базы знаний.

    Без пароля — потому что у проверяльщика Railway пароля нет; закрытый
    healthz означал бы «сервис нездоров» при каждом опросе.
    """
    web = create_app(sandbox).test_client()
    response = web.get("/healthz")
    assert response.status_code == 200
    body = response.get_json()
    assert body["status"] == "ok"
    assert len(body["kb"]) == 12 and body["kb"] != "invalid"


def test_healthz_reports_broken_kb(sandbox: CrmConfig) -> None:
    """Сломанная база знаний видна в проверке живости, а не прячется."""
    (sandbox.kb_dir / "gyms.yaml").write_text("gyms: [", encoding="utf-8")
    web = create_app(sandbox).test_client()
    assert web.get("/healthz").get_json()["kb"] == "invalid"


def test_fresh_install_without_bot_db(sandbox: CrmConfig, tmp_path: Path) -> None:
    """Свежий деплой: бот ещё не запускался, базы диалогов нет — CRM работает.

    Это первое, что видит владелец после развёртывания. Страница с ошибкой на
    старте выглядит как «ничего не работает», хотя всё в порядке.
    """
    empty = CrmConfig(
        root=sandbox.root,
        kb_dir=sandbox.kb_dir,
        media_dir=sandbox.media_dir,
        schema_version=1,
        admin_db=tmp_path / "admin-new.db",
        state_db=tmp_path / "state-new.db",
        bot_db=tmp_path / "нет-такой.db",
        password=sandbox.password,
        timezone=sandbox.timezone,
        secret_key="test",
    )
    web = create_app(empty).test_client()
    web.post("/login", data={"password": empty.password})
    for url in ("/", "/clients/", "/leads/", "/kb/gyms/", "/settings/"):
        assert web.get(url).status_code == 200, url


def test_search_finds_russian_names(client: Any) -> None:
    """Поиск по имени работает с кириллицей.

    Родная ``LOWER()`` в SQLite приводит регистр только у латиницы, поэтому
    «Гульнара» не находилась по запросу «гуль» — то есть поиск по именам
    клиентов не работал вовсе.
    """
    assert "Гульнара" in client.get("/clients/?q=гуль").data.decode()
    assert "Гульнара" in client.get("/clients/?q=ГУЛЬНАРА").data.decode()


def test_cross_site_post_blocked(client: Any, editor: KBEditor) -> None:
    """Запрос с чужой страницы не меняет данные.

    CRM выставлена в интернет, и чужой сайт может отправить форму на её адрес
    вместе с сессионной кукой. Без проверки источника так менялись бы цены и
    снимались администраторы.
    """
    before = editor.load("policies.yaml").get("sla_reply_minutes")
    response = client.post(
        "/kb/policies",
        data={"form_complete": "1", "org_brand": "Чужой", "org_city": "Чужой",
              "sla_reply_minutes": "999", "escalation_pause_minutes": "60"},
        headers={"Origin": "https://зло.example"},
    )
    assert response.status_code == 403
    assert editor.load("policies.yaml").get("sla_reply_minutes") == before


def test_same_site_post_allowed(client: Any, editor: KBEditor) -> None:
    """Обычная отправка со своей же страницы проходит."""
    response = client.post(
        "/kb/policies",
        data={"form_complete": "1", "org_brand": "AINAZAROV TOP TEAM", "org_city": "Костанай",
              "escalation_pause_minutes": "60", "audience_adults_only": "1"},
        headers={"Origin": "http://localhost"},
        base_url="http://localhost",
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert editor.load("policies.yaml")["org_city"] == "Костанай"


def test_partial_settings_post_rejected(client: Any, sandbox: CrmConfig) -> None:
    """Неполная форма настроек не выключает всё разом."""
    client.post(
        "/settings/",
        data={"form_complete": "1", "followup_enabled": "1", "lead_notify": "1",
              "trial_free": "1", "quiet_hours": "21:00-09:00", "work_hours": "10:00-20:00"},
        follow_redirects=True,
    )
    response = client.post("/settings/", data={"quiet_hours": "22:00-08:00"}, follow_redirects=True)
    assert "не полностью" in response.data.decode()
    runtime = load_runtime_settings(sandbox.admin_db)
    assert runtime.followup_enabled is True and runtime.lead_notify is True


def test_media_upload_and_delete(client: Any, editor: KBEditor, sandbox: CrmConfig) -> None:
    """Загрузка материала через браузер: файл ложится в media/, запись — в базу знаний."""
    import io

    # Минимальный валидный PNG: пиксель. Содержимое неважно, важен путь загрузки.
    png = bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
        "890000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
    )
    response = client.post(
        "/kb/media/upload",
        data={
            "file": (io.BytesIO(png), "тренировка.png"),
            "title": "Тренировка младшей группы",
            "when_to_send": "когда спрашивают, как проходят занятия",
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    body = response.data.decode()
    assert "добавлен" in body, body[:400]

    artifacts = {a["id"]: a for a in editor.load("media.yaml")["artifacts"]}
    new_id = next(key for key in artifacts if key.startswith("photo_trenirovka"))
    assert (sandbox.media_dir / artifacts[new_id]["file_path"]).is_file()
    assert artifacts[new_id]["when_to_send_ru"].startswith("когда спрашивают")

    client.post(f"/kb/media/{new_id}/delete", follow_redirects=True)
    assert new_id not in {a["id"] for a in editor.load("media.yaml")["artifacts"]}


def test_upload_rejects_unsupported_format(client: Any, editor: KBEditor) -> None:
    """Формат, который бот не умеет отправлять, отклоняется на входе.

    Файл, сохранённый под чужим расширением, дошёл бы до клиента битым, и
    разбираться пришлось бы уже по его жалобе.
    """
    import io

    before = len(editor.load("media.yaml")["artifacts"])
    response = client.post(
        "/kb/media/upload",
        data={
            "file": (io.BytesIO(b"%PDF-1.4"), "прайс.pdf"),
            "when_to_send": "когда просят прайс",
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "отправлять не умеет" in response.data.decode()
    assert len(editor.load("media.yaml")["artifacts"]) == before


def test_upload_without_description_rejected(client: Any) -> None:
    """Без описания «когда отправлять» материал бесполезен: модель не выберет его."""
    import io

    response = client.post(
        "/kb/media/upload",
        data={"file": (io.BytesIO(b"x"), "фото.jpg"), "when_to_send": ""},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "когда бот должен отправлять" in response.data.decode()


def test_operator_pause_is_editable_and_reaches_the_bot(client: Any, sandbox: CrmConfig) -> None:
    """Владелец задаёт, сколько бот молчит после ответа менеджера.

    Настройка должна доходить до самой паузы, а не оставаться цифрой в
    интерфейсе: именно ею владелец решает, надолго ли он забирает диалог себе.
    """
    from app.config import Settings

    client.post(
        "/settings/",
        data={
            "form_complete": "1",
            "followup_enabled": "1",
            "lead_notify": "1",
            "trial_free": "1",
            "quiet_hours": "21:00-09:00",
            "work_hours": "10:00-20:00",
            "operator_pause_minutes": "45",
        },
        follow_redirects=True,
    )

    runtime = load_runtime_settings(sandbox.admin_db)
    assert runtime.operator_pause_minutes == 45

    base = Settings(wazzup_api_key="k", wazzup_webhook_secret="s" * 24, gemini_api_key="g")
    assert runtime.apply_to(base).pause_operator_minutes == 45


def test_absurd_pause_is_refused(client: Any, sandbox: CrmConfig) -> None:
    """Сутки с лишним и слова не принимаются: это опечатка, а не решение."""
    before = load_runtime_settings(sandbox.admin_db).operator_pause_minutes

    for wrong in ("99999", "полчаса"):
        response = client.post(
            "/settings/",
            data={
                "form_complete": "1",
                "quiet_hours": "21:00-09:00",
                "work_hours": "10:00-20:00",
                "operator_pause_minutes": wrong,
            },
            follow_redirects=True,
        )
        assert "от 0 до 1440" in response.data.decode(), wrong

    assert load_runtime_settings(sandbox.admin_db).operator_pause_minutes == before


def test_zero_pause_means_silence_until_a_human_returns(client: Any, sandbox: CrmConfig) -> None:
    """Ноль — не опечатка, а осмысленный выбор владельца.

    Раньше он отвергался как «бот отвечает поверх человека сразу». Смысл
    обратный: разговор, начатый человеком, остаётся за человеком, пока бота не
    вернут кнопкой или строкой «#бот».
    """
    client.post(
        "/settings/",
        data={
            "form_complete": "1",
            "quiet_hours": "21:00-09:00",
            "work_hours": "10:00-20:00",
            "operator_pause_minutes": "0",
        },
        follow_redirects=True,
    )

    assert load_runtime_settings(sandbox.admin_db).operator_pause_minutes == 0


# --------------------------------------------------------------------------- #
# Выключатель бота (владелец 19.10.2026: «пока что отключи бота»)
# --------------------------------------------------------------------------- #
def test_switched_off_bot_is_announced_on_every_page(client: Any, sandbox: CrmConfig) -> None:
    for url in ("/", "/clients/", "/settings/"):
        assert "Бот выключен" in client.get(url).get_data(as_text=True), url

    store = AdminStore(sandbox.admin_db)
    store.set("bot_enabled", "on")
    store.close()
    assert "Бот выключен" not in client.get("/").get_data(as_text=True)


def test_the_bot_is_turned_on_from_the_settings_page(client: Any, sandbox: CrmConfig) -> None:
    page = client.get("/settings/").get_data(as_text=True)
    assert "Бот отвечает клиентам" in page

    fields = form_fields(page)
    fields["bot_enabled"] = "1"
    response = client.post("/settings/", data=fields, follow_redirects=True).get_data(as_text=True)

    assert load_runtime_settings(sandbox.admin_db).bot_enabled is True
    assert "21:00-09:00, получено" not in response, "сохранение страницы не должно кончаться ошибкой"
    assert "Настройки сохранены" in response


def test_auto_reply_texts_are_saved_as_text(client: Any, sandbox: CrmConfig) -> None:
    """Поле автоответов проверялось как время «21:00-09:00» и не сохранялось никогда."""
    page = client.get("/settings/").get_data(as_text=True)
    # Варианты — с новой строки, а однострочное поле браузер склеивает в одну строку.
    assert '<textarea name="auto_greeting_texts"' in page
    fields = form_fields(page)
    fields["auto_greeting_texts"] = "ЖМИ ОТПРАВИТЬ\nМы скоро ответим"

    response = client.post("/settings/", data=fields, follow_redirects=True).get_data(as_text=True)

    assert "нужен формат" not in response
    assert AdminStore(sandbox.admin_db).get("auto_greeting_texts") == "ЖМИ ОТПРАВИТЬ\nМы скоро ответим"


def test_operator_reply_pause_zero_means_until_resumed(sandbox: CrmConfig) -> None:
    """Пауза после ответа человека «0» — до «Вернуть бота», а не минута (перепроверка 19.10.2026)."""
    import sqlite3

    from crm.botdb import BotData
    from crm.views.clients import _operator_pause_minutes

    app = create_app(sandbox)
    with app.app_context():
        assert _operator_pause_minutes() == 0, "владелец по умолчанию просит молчать до возврата"

    assert BotData(sandbox.bot_db).pause_bot("c1", "wa:c1", minutes=0)
    with sqlite3.connect(sandbox.bot_db) as conn:
        row = conn.execute(
            "SELECT paused, paused_until, resume_policy FROM escalation_state WHERE conversation_id='c1'"
        ).fetchone()
    assert row == (1, None, "manual_only"), row

    assert BotData(sandbox.bot_db).pause_bot("c1", "wa:c1", minutes=30)
    with sqlite3.connect(sandbox.bot_db) as conn:
        row = conn.execute(
            "SELECT paused_until IS NOT NULL, resume_policy FROM escalation_state WHERE conversation_id='c1'"
        ).fetchone()
    assert row == (1, "timeout"), "пауза на срок снова снимается сама"


# --------------------------------------------------------------------------- #
# Клиент ждёт ответа: «Вернуть бота» отвечает на висящее (07.12.2026)
# --------------------------------------------------------------------------- #
def _waiting_message(sandbox: CrmConfig, *, ago: timedelta, text: str = "Хочу на пробное") -> None:
    """Свежее сообщение клиента c1 без ответа (старые строки песочницы — август)."""
    import sqlite3

    moment = (datetime.now(tz=timezone.utc) - ago).strftime("%Y-%m-%d %H:%M:%S.%f")
    with sqlite3.connect(sandbox.bot_db) as conn:
        conn.execute(
            "INSERT INTO message (id, conversation_id, direction, author, msg_type, text_raw, status,"
            " created_at) VALUES ('m-wait', 'c1', 'in', 'client', 'text', ?, 'inbound', ?)",
            (text, moment),
        )


def _outbox_to(sandbox: CrmConfig, *, chat_id: str, state: str = "sent") -> None:
    import sqlite3

    moment = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
    payload = json.dumps({"kind": "bot_reply", "chat_id": chat_id, "text": "Ответ"})
    with sqlite3.connect(sandbox.bot_db) as conn:
        conn.execute(
            "INSERT INTO outbox_message (id, conversation_id, crm_message_id, payload, state, attempts,"
            " created_at, updated_at) VALUES ('o-new', 'c1', 'o-new', ?, ?, 1, ?, ?)",
            (payload, state, moment, moment),
        )


def test_waiting_client_is_seen_with_the_bots_rules(sandbox: CrmConfig) -> None:
    from crm.botdb import BotData

    bot = BotData(sandbox.bot_db, tz=sandbox.timezone)
    assert bot.waiting_since("c1") is None, "августовское сообщение старше недели"

    _waiting_message(sandbox, ago=timedelta(hours=2))
    assert bot.waiting_since("c1") is not None

    _outbox_to(sandbox, chat_id="77000000999")
    assert bot.waiting_since("c1") is not None, "карточка администратору — не ответ клиенту"


def test_a_reply_to_the_client_ends_the_wait(sandbox: CrmConfig) -> None:
    from crm.botdb import BotData

    _waiting_message(sandbox, ago=timedelta(hours=2))
    _outbox_to(sandbox, chat_id="7700")

    assert BotData(sandbox.bot_db, tz=sandbox.timezone).waiting_since("c1") is None


def test_an_undelivered_reply_does_not_end_the_wait(sandbox: CrmConfig) -> None:
    from crm.botdb import BotData

    _waiting_message(sandbox, ago=timedelta(hours=2))
    _outbox_to(sandbox, chat_id="7700", state="failed")

    assert BotData(sandbox.bot_db, tz=sandbox.timezone).waiting_since("c1") is not None


def test_week_old_wait_is_not_promised(sandbox: CrmConfig) -> None:
    from crm.botdb import BotData

    _waiting_message(sandbox, ago=timedelta(days=8))

    assert BotData(sandbox.bot_db, tz=sandbox.timezone).waiting_since("c1") is None


def test_card_offers_the_bot_to_answer_a_waiting_client(client: Any, sandbox: CrmConfig) -> None:
    """Бот не на паузе, а клиенту не ответили (заявка 05.12) — кнопка «Ответить клиенту ботом»."""
    _waiting_message(sandbox, ago=timedelta(hours=2))

    page = client.get("/clients/c1").get_data(as_text=True)

    assert "Ответить клиенту ботом" in page
    assert "ему никто не ответил" in page


def test_card_without_a_wait_has_no_answer_button(client: Any) -> None:
    page = client.get("/clients/c1").get_data(as_text=True)

    assert "Ответить клиенту ботом" not in page


def test_paused_card_says_the_bot_will_answer_on_return(client: Any, sandbox: CrmConfig) -> None:
    client.post("/clients/c1/pause", data={"minutes": "30"})
    _waiting_message(sandbox, ago=timedelta(hours=2))

    page = client.get("/clients/c1").get_data(as_text=True)

    assert "Вернуть бота в диалог" in page
    assert "он сразу ответит на это сообщение" in page


def test_return_with_a_waiting_client_promises_an_answer(client: Any, sandbox: CrmConfig) -> None:
    _waiting_message(sandbox, ago=timedelta(hours=2))

    page = client.post("/clients/c1/resume", follow_redirects=True).get_data(as_text=True)

    assert "ответит на сообщение клиента" in page


def test_return_without_a_wait_says_the_usual(client: Any) -> None:
    page = client.post("/clients/c1/resume", follow_redirects=True).get_data(as_text=True)

    assert "Бот снова отвечает в этом диалоге." in page


def test_return_creates_the_row_the_bot_looks_for(client: Any, sandbox: CrmConfig) -> None:
    """Диалог без паузы в истории: возврату нужна строка, по которой бот найдёт его."""
    import sqlite3

    with sqlite3.connect(sandbox.bot_db) as conn:
        conn.execute("DELETE FROM escalation_state WHERE conversation_id='c1'")
    _waiting_message(sandbox, ago=timedelta(hours=2))

    client.post("/clients/c1/resume")

    with sqlite3.connect(sandbox.bot_db) as conn:
        row = conn.execute(
            "SELECT paused, resumed_at, operator_last_seen_at FROM escalation_state WHERE conversation_id='c1'"
        ).fetchone()
    assert row is not None and row[0] == 0
    assert row[1] is not None and row[1] == row[2], "бот узнаёт возврат человеком по равенству отметок"
