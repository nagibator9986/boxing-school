"""Возврат клиентов: список из разбора старых переписок, проверка, черновики, итоги.

Путь контакта: человек отмечает исход (кто уже занимается, кто был на пробном и не
купил, кто не дошёл) → первое сообщение: пишет администратор сама с номера бота (кнопка
«WhatsApp ↗» с черновиком) или бот, одобренное, по очереди → ответ клиента ведёт бот →
молчит — одно напоминание, затем касания через месяц, три и полгода. Туда же, в касания,
бот сам приводит тех, кто не ответил на его дожим (владелец, 26.11.2026). Статус — по
переписке (ответил, записался, купил, стоп) или по отметке человека. Пишет воркер бота
(``app/workers/tasks_campaign.py``); здесь — решения человека.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from app.campaign.contacts import (
    MANUAL_STARTABLE,
    CampaignOutcome,
    CampaignResult,
    CampaignStatus,
    next_touch_at,
)
from app.kb.models import CampaignPolicy
from app.logging_conf import get_logger
from crm.app import config, login_required, snapshot
from crm.campaign_excel import IMPORTABLE_SHEETS, PREFERRED_SHEET, parse_workbook
from crm.campaign_store import MAX_MESSAGE_CHARS, CampaignStore, ContactRow, StoreBusy
from crm.forms import choice, opt_text, text

bp = Blueprint("campaign", __name__, url_prefix="/campaign")

_log = get_logger(__name__)

#: Единый список (владелец, 27.11.2026: «здесь оставь одну вкладку»): группы по порядку —
#: ключ (он же якорь на странице), заголовок, статусы. Первое сообщение пишет администратор
#: сама, поэтому отдельные вкладки проверки, черновиков и одобрения больше не нужны.
GROUPS: Final[tuple[tuple[str, str, tuple[str, ...]], ...]] = (
    # Кому писать: статус проставлен по данным разбора или человеком (владелец 30.11.2026:
    # «сразу проставить статусы на основе данных», «оплатил» уходит в «не пишем»).
    (
        "write",
        "Написать",
        tuple(
            status.value
            for status in (
                CampaignStatus.READY,
                CampaignStatus.DRAFT,
                CampaignStatus.APPROVED,
                CampaignStatus.UNDELIVERED,
            )
        ),
    ),
    # Пока не писать — у каждого причина: пробное впереди, свежий разговор с ботом,
    # администратор в диалоге, разбор не понял переписку. Статусы остальным ставят данные
    # (``auto_decision``); как причина пройдёт, бот сам перенесёт контакт в «Написать».
    ("check", "Пока не писать", (CampaignStatus.NEEDS_CHECK.value,)),
    (
        "waiting",
        "Ждём ответа",
        tuple(status.value for status in (CampaignStatus.SENT, CampaignStatus.WINBACK, CampaignStatus.NO_ANSWER)),
    ),
    (
        "answered",
        "Ответили",
        tuple(
            status.value
            for status in (CampaignStatus.REPLIED, CampaignStatus.BOOKED, CampaignStatus.BOUGHT, CampaignStatus.DECLINED)
        ),
    ),
    ("closed", "Не пишем", (CampaignStatus.EXCLUDED.value, CampaignStatus.OPTED_OUT.value)),
)

#: Вкладки (владелец 30.11.2026: «то, что бот уже собирает по дожиму, — в отдельную вкладку»).
VIEWS: Final[dict[str, str]] = {
    "chats": "Старые чаты",
    "nudges": "После дожима бота",
}

#: Как показать отметку исхода: кнопки — из ``OUTCOME_TITLES``, а «по данным» и «не писать»
#: ставит не кнопка исхода.
OUTCOME_LABELS: Final[dict[str, str]] = {}

#: Кому кнопка «WhatsApp ↗» предлагает написать первым: там сообщение администратора с
#: номера бота начинает круг, и дальше разговор ведёт бот (``app.campaign.manual``).
STARTABLE: Final[frozenset[str]] = frozenset(status.value for status in MANUAL_STARTABLE)

#: Кто начал круг — подпись в списке и карточке.
STARTED_TITLES: Final[dict[str, str]] = {
    "bot": "первое сообщение — бот",
    "manager": "первое сообщение — администратор",
    "nudges": "не ответил на дожим бота",
}

#: WhatsApp Web: чат с номером открывается сразу, текст стоит в поле ввода — остаётся Enter.
WHATSAPP_WEB: Final[str] = "https://web.whatsapp.com/send"

SEGMENT_TITLES: Final[dict[str, str]] = {
    "faded": "Интерес затих до записи",
    "no_reply": "Школа не ответила",
    "booked_unknown": "Записан — дошёл ли, неизвестно",
    "after_trial": "Был на пробном — купил ли, неизвестно",
    "no_show": "Не пришёл на пробное",
    "invoice": "Просил счёт — оплата неизвестна",
    "later": "Просил написать позже",
    "former": "Занимался раньше",
    "live": "Разговор идёт сейчас",
    "other_program": "Другая программа",
    "current_client": "Уже занимается",
    "refused": "Отказался",
    "not_client": "Не клиент",
    "unclear": "Не хватает контекста (голосовые)",
    "unknown": "Этап не распознан",
    "after_nudges": "Не ответил на дожим бота",
}

STATUS_TITLES: Final[dict[str, str]] = {
    "needs_check": "Проверить",
    "ready": "Черновик пишется",
    "draft": "Черновик",
    "approved": "Одобрен",
    "sent": "Отправлено",
    "replied": "Ответил",
    "booked": "Записался",
    "bought": "Купил",
    "declined": "Отказ",
    "no_answer": "Не ответил",
    "opted_out": "Стоп",
    "undelivered": "Не доставлено",
    "excluded": "Не пишем",
    "winback": "Ждёт касания",
}

#: Цвет метки статуса: хорошо, ждём, плохо.
STATUS_TONES: Final[dict[str, str]] = {
    "replied": "ok", "booked": "ok", "bought": "ok", "approved": "ok",
    "declined": "bad", "opted_out": "bad", "undelivered": "bad", "excluded": "bad", "no_answer": "bad",
}

#: Итог после сообщения — кнопки во вкладке «Отправлены».
RESULT_TITLES: Final[dict[str, str]] = {
    CampaignResult.BOOKED.value: "Записался",
    CampaignResult.BOUGHT.value: "Купил",
    CampaignResult.DECLINED.value: "Отказ",
}

#: Что сказать, когда база бота занята записью: бот пишет в тот же файл.
BUSY: Final[str] = "База бота сейчас занята — повторите через минуту. Ничего не потеряно."

#: Кнопки проверки — в том порядке, в каком их чаще нажимают.
OUTCOME_TITLES: Final[dict[str, str]] = {
    CampaignOutcome.BOUGHT.value: "Купил / занимается",
    CampaignOutcome.CAME.value: "Был, не купил",
    CampaignOutcome.NO_SHOW.value: "Не пришёл",
    CampaignOutcome.WRITE.value: "Писать можно",
    CampaignOutcome.REFUSED.value: "Отказ",
    CampaignOutcome.NOT_CLIENT.value: "Не клиент",
    CampaignOutcome.LATER.value: "Позже",
}


OUTCOME_LABELS.update(OUTCOME_TITLES, auto="по данным разбора (автоматически)", stop="«Не писать»")


def _store() -> CampaignStore:
    cfg = config()
    return CampaignStore(cfg.bot_db, tz=cfg.timezone, silent_numbers=_silent_numbers())


def _silent_numbers() -> frozenset[str]:
    """Номера, которым бот не пишет: сотрудники, номер для заявок, бухгалтер, рабочие чаты."""
    try:
        from app.admin.runtime_settings import load_runtime_settings
        from app.config import get_settings
        from app.core.ignore_list import silent_numbers

        runtime = load_runtime_settings(config().admin_db)
        return silent_numbers(runtime.apply_to(get_settings()), runtime)
    except Exception as exc:  # noqa: BLE001 - без списка сверка всё равно работает
        _log.warning("campaign_silent_numbers_unavailable", error=type(exc).__name__)
        return frozenset()


def _now() -> datetime:
    return datetime.now(tz=UTC)


@bp.route("/")
@login_required
def index() -> Any:
    """Один список: кому написать, кто молчит, кто ответил, кому не пишем.

    У каждого, кому пора написать, — готовый текст и ссылка на WhatsApp Web, где он уже
    стоит в поле: администратор правит и отправляет с номера бота, дальше ведёт бот.
    """
    store = _store()
    segment = text(request.args, "segment")
    view = choice(request.args, "view", VIEWS, default="chats")
    funnel = store.funnel(since=_day_start())
    every = tuple(status for _, _, statuses in GROUPS for status in statuses)
    everyone = store.contacts(statuses=every, segment=segment, limit=5000)
    views = {key: [c for c in everyone if _view_of(c) == key] for key in VIEWS}
    contacts = views[view]
    days = _winback_days()
    touches = {c.id: _touch_plan(c, days) for c in contacts if c.status == CampaignStatus.WINBACK.value}
    kb = _kb_or_none()
    far = datetime.max.replace(tzinfo=UTC)
    groups = []
    for key, title, statuses in GROUPS:
        members = [c for c in contacts if c.status in statuses]
        if key == "waiting":
            # Сверху — кому бот напишет раньше: касание по сроку, «ждём» по времени сообщения.
            members.sort(key=lambda c: (touches[c.id]["next_at"] or far) if c.id in touches else far)
        groups.append({"key": key, "title": title, "contacts": members})
    return render_template(
        "campaign.html",
        ready=store.ready,
        view=view,
        views={key: (title, len(views[key])) for key, title in VIEWS.items()},
        groups=groups,
        prefill={c.id: _prefill(c, kb) for c in contacts if c.status in GROUPS[0][2]},
        total=funnel.total,
        funnel=funnel,
        to_write=sum(funnel.statuses.get(status, 0) for status in GROUPS[0][2]),
        pult=_pult(),
        segment=segment,
        segments=store.segment_counts(statuses=every),
        whatsapp_web=WHATSAPP_WEB,
        startable=STARTABLE,
        started_titles=STARTED_TITLES,
        touches=touches,
        segment_titles=SEGMENT_TITLES,
        status_titles=STATUS_TITLES,
        status_tones=STATUS_TONES,
        outcome_titles=OUTCOME_TITLES,
        sheets=IMPORTABLE_SHEETS,
    )


def _view_of(contact: ContactRow) -> str:
    """Вкладка контакта: старые чаты из разбора или те, кого бот собрал после дожима."""
    return "nudges" if contact.started_by == "nudges" or contact.segment == "after_nudges" else "chats"


def _kb_or_none() -> Any:
    try:
        return snapshot()
    except Exception:  # noqa: BLE001 - без базы знаний текстов-заготовок нет, список всё равно нужен
        return None


def _prefill(contact: ContactRow, kb: Any) -> str:
    """Текст, который встанет в поле WhatsApp Web: одобренный, черновик бота, иначе шаблон.

    Шаблон — первое сообщение сегмента из базы знаний (``campaign.first_*``) с обращением
    по имени, если оно надёжно; его правит владелец в «Готовых фразах», а администратор —
    прямо в WhatsApp перед отправкой.
    """
    ready = (contact.approved_text or contact.draft_text or "").strip()
    if ready or kb is None:
        return ready
    from app.campaign.contacts import CampaignSegment
    from app.campaign.messages import address_name, compose, template_body
    from app.types import Language

    try:
        segment = CampaignSegment(contact.segment)
    except ValueError:
        segment = CampaignSegment.UNKNOWN
    try:
        body = template_body(kb, segment, Language.RU)
        if body is None:
            return ""
        return compose(kb, body, name=address_name(contact.parent_name), lang=Language.RU) or ""
    except Exception:  # noqa: BLE001 - заготовка — удобство, без неё ссылка просто откроет чат
        return ""


def _winback_days() -> list[float]:
    """Сроки касаний из базы знаний; не читается — по умолчанию, как у бота."""
    try:
        return list(snapshot().policies.campaign.winback_days)
    except Exception:  # noqa: BLE001 - страница не падает из-за базы знаний
        return list(CampaignPolicy().winback_days)


def _touch_plan(contact: ContactRow, days: list[float]) -> dict[str, Any]:
    """Касания контакта: сколько ушло из скольких и когда следующее (по часам школы)."""
    since = contact.winback_since
    step = int(contact.winback_step or 0)
    upcoming = next_touch_at(since, step, days)
    return {"done": step, "total": len(days), "next_at": upcoming, "due": upcoming is not None and upcoming <= _now()}


def _pult() -> dict[str, Any]:
    """Состояние рассылки для пульта: включена ли, лимит, часы и что ей мешает."""
    from app.admin.runtime_settings import load_runtime_settings

    runtime = load_runtime_settings(config().admin_db)
    start, end = runtime.campaign_hours
    problems: list[str] = []
    if not runtime.bot_enabled:
        problems.append(
            "Бот выключен («Бот отвечает клиентам» в настройках): ответы клиентов вести некому, "
            "поэтому ни рассылка, ни напоминания с касаниями не идут."
        )
    if runtime.campaign_daily_limit <= 0:
        problems.append("Сообщений в день — 0: рассылка ничего не отправит.")
    if not _templates_ready():
        problems.append(
            "В базе знаний нет текстов возврата (группа campaign в «Системных фразах»): черновики не пишутся."
        )
    problems.extend(_model_problems())
    due = _touches_due()
    if due and runtime.bot_enabled and not runtime.winback_enabled:
        problems.append(
            f"Касаний, которым пора уйти: {due}. Они ждут — «Бот сам ведёт возврат» выключен."
        )
    return {
        "enabled": runtime.campaign_enabled,
        "winback_enabled": runtime.winback_enabled,
        "bot_enabled": runtime.bot_enabled,
        "limit": runtime.campaign_daily_limit,
        "hours": f"{start // 60:02d}:{start % 60:02d}–{end // 60:02d}:{end % 60:02d}",
        "touches_due": due,
        "problems": problems,
    }


def _touches_due() -> int:
    """Скольким касание уже пора — по срокам из базы знаний."""
    days = _winback_days()
    now = _now()
    contacts = _store().contacts(statuses=(CampaignStatus.WINBACK.value,), limit=5000)
    return sum(1 for c in contacts if (at := next_touch_at(c.winback_since, c.winback_step, days)) is not None and at <= now)


def _model_problems() -> list[str]:
    """Модель не отвечает — тому, кто ответит на рассылку, бот ответит карточками и «сбоем»."""
    try:
        from crm.app import data
        from crm.health import _model_issues

        issues = _model_issues(data())
    except Exception as exc:  # noqa: BLE001 - пульт не имеет права падать из-за проверки
        _log.warning("campaign_model_check_failed", error=type(exc).__name__)
        return []
    return [
        f"{issue.title}. Клиенты, которые ответят на рассылку, получат карточки вместо разговора, а черновики "
        f"пишутся по шаблону. {issue.detail}"
        for issue in issues
    ]


def _templates_ready() -> bool:
    """Есть ли в базе знаний тексты первых сообщений.

    Достаточно найти ключ в файле: разбирать и проверять всю базу на каждое открытие
    страницы незачем — сломанную базу показывает «Обзор».
    """
    try:
        return "campaign.first_faded:" in (config().kb_dir / "i18n.yaml").read_text(encoding="utf-8")
    except OSError as exc:
        _log.warning("campaign_kb_unavailable", error=type(exc).__name__)
        return False


@bp.route("/switch", methods=["POST"])
@login_required
def switch() -> Any:
    """Включить или выключить рассылку или «бот сам ведёт возврат» — те же настройки, что
    в «Настройках бота»."""
    from app.admin.admin_store import AdminStore

    turn_on = text(request.form, "state") == "on"
    winback = text(request.form, "which") == "winback"
    store = AdminStore(config().admin_db)
    try:
        store.set("winback_enabled" if winback else "campaign_enabled", "on" if turn_on else "off")
        bot_on = store.get("bot_enabled") in ("on", "true", "1")
    finally:
        store.close()
    if winback:
        if turn_on and not bot_on:
            flash("Включено, но бот выключен — напоминания и касания не пойдут, пока его не включат в настройках.", "error")
        elif turn_on:
            flash("Бот сам ведёт «Возврат клиентов»: напоминание и касания уйдут по сроку, по одному, в часы рассылки.", "ok")
        else:
            flash("Бот больше не пишет сам никому из списка: ни напоминаний, ни касаний. Ответы клиентам ведёт как обычно.", "ok")
        _log.info("winback_switched", enabled=turn_on)
        return redirect(url_for("campaign.index", tab=text(request.form, "tab") or "check"))
    if turn_on and not bot_on:
        flash("Рассылка включена, но бот выключен — сообщения не пойдут, пока его не включат в настройках.", "error")
    elif turn_on:
        flash("Рассылка включена. Одобренные сообщения уйдут по одному, в часы рассылки.", "ok")
    else:
        flash("Рассылка выключена. Ничего не уходит; черновики и одобрения сохранены.", "ok")
    _log.info("campaign_switched", enabled=turn_on)
    return redirect(url_for("campaign.index", tab=text(request.form, "tab") or "check"))


@bp.route("/import", methods=["POST"])
@login_required
def upload() -> Any:
    """Загрузка Excel разбора. Файл не сохраняется: из него берутся только нужные поля."""
    store = _store()
    if not store.ready:
        flash("Таблица возврата появится после перезапуска бота — тогда загрузите файл ещё раз.", "error")
        return redirect(url_for("campaign.index"))
    upload_file = request.files.get("file")
    if upload_file is None or not upload_file.filename:
        flash("Файл не выбран.", "error")
        return redirect(url_for("campaign.index"))
    if Path(upload_file.filename).suffix.lower() != ".xlsx":
        flash("Нужен файл Excel (.xlsx) из разбора переписок.", "error")
        return redirect(url_for("campaign.index"))
    sheet = choice(request.form, "sheet", IMPORTABLE_SHEETS, default=PREFERRED_SHEET)
    # Лист по умолчанию — с прежней поблажкой: нет его в файле — первый лист с нужными колонками.
    parsed = parse_workbook(io.BytesIO(upload_file.read()), sheet=None if sheet == PREFERRED_SHEET else sheet)
    if not parsed.rows:
        flash(" ".join(parsed.errors) or "В файле нет ни одного контакта.", "error")
        return redirect(url_for("campaign.index"))
    now = _now()
    try:
        report = store.import_rows(parsed.rows, batch=f"{upload_file.filename} · {now:%d.%m.%Y}", now=now)
    except StoreBusy:
        flash(BUSY, "error")
        return redirect(url_for("campaign.index"))
    message = (
        f"Лист «{parsed.sheet}»: новых {report.added}, обновлено {report.updated}, "
        f"без смены статуса (проверены вами, просили не писать или им уже писали) {report.kept}. "
        f"Поправлено по переписке бота (записан, стоп, свежий диалог): {report.reconciled}."
    )
    if parsed.duplicates:
        message += f" Повторы номеров в файле пропущены: {parsed.duplicates}."
    if parsed.errors:
        # Какие именно строки — иначе их не найти в файле на двести строк.
        shown = " ".join(parsed.errors[:3]) + (" …" if len(parsed.errors) > 3 else "")
        message += f" Не разобрано строк: {len(parsed.errors)}. {shown}"
    flash(message, "ok")
    _log.info("campaign_import", added=report.added, updated=report.updated, kept=report.kept,
              reconciled=report.reconciled, skipped=len(parsed.errors))
    return redirect(url_for("campaign.index"))


@bp.route("/reconcile", methods=["POST"])
@login_required
def recheck() -> Any:
    """Сверить список с перепиской бота заново."""
    try:
        changed = _store().reconcile_all(now=_now())
    except StoreBusy:
        flash(BUSY, "error")
    else:
        flash(f"Сверено с перепиской бота. Изменилось: {changed}.", "ok")
    return redirect(url_for("campaign.index", tab=text(request.form, "tab") or "check"))


@bp.route("/approve", methods=["POST"])
@login_required
def approve_all() -> Any:
    """Одобрить черновики со страницы как есть."""
    ids = request.form.getlist("ids")
    try:
        approved = _store().approve_many(ids, now=_now())
    except StoreBusy:
        flash(BUSY, "error")
    else:
        skipped = len(set(ids)) - approved
        message = f"Одобрено: {approved}."
        if skipped:
            message += f" Не одобрено {skipped}: их уже отправили, вернули на проверку или бот увидел запрет."
        flash(message, "ok" if approved else "error")
    return redirect(url_for("campaign.index", tab="drafts", segment=text(request.form, "segment") or None))


@bp.route("/retry", methods=["POST"])
@login_required
def retry() -> Any:
    """Отправить недоставленные заново: одного (``contact_id``) или всех сразу."""
    store = _store()
    one = text(request.form, "contact_id")
    ids = [one] if one else store.undelivered()
    try:
        changed = store.retry(ids, now=_now())
    except StoreBusy:
        flash(BUSY, "error")
        return _back(one) if one else redirect(url_for("campaign.index", tab="sent"))
    if not changed:
        flash("Отправлять заново некого: недоставленных нет или у них нет одобренного текста.", "error")
    else:
        on = _pult()["enabled"]
        flash(
            f"Отправятся заново: {changed}, по одному с паузой."
            + ("" if on else " Рассылка сейчас выключена — включите её, и сообщения пойдут.")
            + " Если вы перед этим писали клиенту с номера бота, бот сам вернётся в диалог.",
            "ok" if on else "error",
        )
    return _back(one) if one else redirect(url_for("campaign.index", tab="sent"))


@bp.route("/redraft-all", methods=["POST"])
@login_required
def redraft_all() -> Any:
    """Переписать все черновики, которые человек не правил: после смены правил или текстов."""
    store = _store()
    try:
        changed = store.redraft(store.drafts_to_rewrite(), now=_now())
    except StoreBusy:
        flash(BUSY, "error")
    else:
        flash(f"Пишутся заново: {changed}. Бот напишет их в ближайшие минуты, по три в минуту.", "ok")
    return redirect(url_for("campaign.index", tab="drafts"))


@bp.route("/redraft-templates", methods=["POST"])
@login_required
def redraft_templates() -> Any:
    """Переписать моделью все черновики по шаблону — когда модель снова отвечает."""
    store = _store()
    try:
        changed = store.redraft(store.template_drafts(), now=_now())
    except StoreBusy:
        flash(BUSY, "error")
    else:
        flash(f"Пишутся заново: {changed}. Бот возьмётся за них в ближайшие минуты.", "ok")
    return redirect(url_for("campaign.index", tab="drafts"))


@bp.route("/<contact_id>")
@login_required
def show(contact_id: str) -> Any:
    """Карточка контакта: итог переписки, проверка, сообщение, итог."""
    contact = _store().contact(contact_id)
    if contact is None:
        abort(404)
    days = _winback_days()
    return render_template(
        "campaign_contact.html",
        contact=contact,
        touch=_touch_plan(contact, days) if contact.status == CampaignStatus.WINBACK.value else None,
        prefill=_prefill(contact, _kb_or_none()) if contact.status in GROUPS[0][2] else "",
        winback_days=days,
        startable=STARTABLE,
        started_titles=STARTED_TITLES,
        whatsapp_web=WHATSAPP_WEB,
        view=_view_of(contact),
        tab=_tab_of(contact.status),
        segment_titles=SEGMENT_TITLES,
        status_titles=STATUS_TITLES,
        status_tones=STATUS_TONES,
        outcome_titles=OUTCOME_TITLES,
        outcome_labels=OUTCOME_LABELS,
        result_titles=RESULT_TITLES,
        max_chars=MAX_MESSAGE_CHARS,
    )


@bp.route("/<contact_id>/message", methods=["POST"])
@login_required
def message(contact_id: str) -> Any:
    """Черновик: сохранить правку, одобрить, переписать заново, вернуть из одобренных."""
    action = choice(request.form, "action", ("save", "approve", "redraft", "unapprove"), default="")
    back = _back(contact_id)
    store = _store()
    now = _now()
    try:
        if action == "redraft":
            if store.redraft([contact_id], now=now):
                flash("Черновик пишется заново — бот напишет его в ближайшие минуты.", "ok")
            else:
                flash("Этот черновик уже не переписать: сообщение отправлено или контакт закрыт.", "error")
            return back
        if action == "unapprove":
            if store.unapprove(contact_id, now=now):
                flash("Возвращено в черновики — сообщение не уйдёт, пока его снова не одобрят.", "ok")
            else:
                flash("Вернуть нельзя: сообщение уже отправлено или контакт не одобрен.", "error")
            return back
        body = text(request.form, "text").strip()
        if not body:
            flash("Пустое сообщение отправлять нечего.", "error")
            return back
        if len(body) > MAX_MESSAGE_CHARS:
            flash(f"Слишком длинно: {len(body)} знаков, можно до {MAX_MESSAGE_CHARS}.", "error")
            return back
        if action == "approve":
            saved = store.approve(contact_id, body, now=now)
            if saved is None:
                flash("Одобрить нельзя: черновика нет — сообщение отправлено, контакт закрыт или черновик ещё пишется.", "error")
            else:
                _flash_result("Одобрено — уйдёт по очереди.", saved, expected=CampaignStatus.APPROVED.value)
            return back
        if action == "save":
            if store.save_draft(contact_id, body, now=now) is None:
                flash("Сохранить нельзя: черновика уже нет.", "error")
            else:
                flash("Черновик сохранён.", "ok")
            return back
    except StoreBusy:
        flash(BUSY, "error")
        return back
    flash("Не понятно, что сделать с черновиком.", "error")
    return back


@bp.route("/<contact_id>/result", methods=["POST"])
@login_required
def result(contact_id: str) -> Any:
    """Итог после сообщения по отметке человека: записался, купил, отказ."""
    value = choice(request.form, "result", RESULT_TITLES, default="")
    back = _back(contact_id)
    if not value:
        flash("Не выбран итог.", "error")
        return back
    try:
        saved = _store().set_result(contact_id, CampaignResult(value), now=_now(), note=opt_text(request.form, "note"))
    except StoreBusy:
        flash(BUSY, "error")
        return back
    if saved is None:
        flash("Итог ставится только тем, кому уже написали, — и не после «стоп».", "error")
    else:
        flash(f"Отмечено: {RESULT_TITLES[value]}.", "ok")
    return back


@bp.route("/<contact_id>/outcome", methods=["POST"])
@login_required
def outcome(contact_id: str) -> Any:
    """Отметка исхода — из списка одной кнопкой или из карточки с датой и заметкой."""
    value = choice(request.form, "outcome", OUTCOME_TITLES, default="")
    back = _back(contact_id)
    if not value:
        flash("Не выбран исход.", "error")
        return back
    result = CampaignOutcome(value)
    not_before = _local_date(text(request.form, "not_before"))
    if result is CampaignOutcome.LATER and not_before is None:
        flash("Для «Позже» укажите дату — с неё можно будет писать.", "error")
        return redirect(url_for("campaign.show", contact_id=contact_id))
    try:
        saved = _store().set_outcome(
            contact_id, result, now=_now(), not_before=not_before, note=opt_text(request.form, "note")
        )
    except StoreBusy:
        flash(BUSY, "error")
        return back
    if saved is None:
        flash("Этот контакт уже не на проверке — отметку не поставить.", "error")
        return back
    _flash_result(f"Отмечено: {OUTCOME_TITLES[value]}.", saved, expected=_expected_status(result))
    return back


@bp.route("/<contact_id>/stop", methods=["POST"])
@login_required
def stop(contact_id: str) -> Any:
    """«Больше не писать»: ни напоминаний, ни касаний этому клиенту."""
    try:
        stopped = _store().stop(contact_id, now=_now())
    except StoreBusy:
        flash(BUSY, "error")
        return _back(contact_id)
    if stopped:
        flash("Больше не пишем: ни напоминаний, ни касаний. Если клиент напишет сам — бот ответит.", "ok")
    else:
        flash("Остановить нечего: бот этому клиенту сам и так не пишет.", "error")
    return _back(contact_id)


@bp.route("/<contact_id>/restore", methods=["POST"])
@login_required
def restore(contact_id: str) -> Any:
    """Вернуть контакт на проверку."""
    try:
        restored = _store().restore(contact_id, now=_now())
    except StoreBusy:
        flash(BUSY, "error")
        return _back(contact_id)
    if restored is None:
        flash("Этот контакт вернуть на проверку нельзя.", "error")
    else:
        _flash_result("Контакт возвращён на проверку.", restored, expected=CampaignStatus.NEEDS_CHECK.value)
    return _back(contact_id)


def _tab_of(status: str) -> str:
    """Группа списка, где виден контакт в этом статусе (якорь на странице)."""
    return next((key for key, _, statuses in GROUPS if status in statuses), "write")


def _day_start() -> datetime:
    """Полночь по часам школы — с неё считается «отправлено сегодня»."""
    try:
        zone = ZoneInfo(config().timezone)
    except Exception:  # noqa: BLE001 - кривое имя зоны не повод падать
        zone = ZoneInfo("Asia/Almaty")
    return datetime.now(tz=zone).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)


def _expected_status(outcome: CampaignOutcome) -> str:
    """Какой статус даёт отметка, если бот ей не мешает."""
    closed = (CampaignOutcome.BOUGHT, CampaignOutcome.REFUSED, CampaignOutcome.NOT_CLIENT)
    return (CampaignStatus.EXCLUDED if outcome in closed else CampaignStatus.READY).value


def _flash_result(done: str, contact: ContactRow, *, expected: str) -> None:
    """Отметка сохранена; если переписка бота её перекрыла — сказать почему, а не молчать."""
    if contact.status == expected:
        flash(done, "ok")
        return
    flash(
        f"{done} Но по переписке бота контакт теперь «{STATUS_TITLES.get(contact.status, contact.status)}»: "
        f"{contact.status_reason or 'см. карточку'}.",
        "error",
    )


def _back(contact_id: str) -> Any:
    """Назад туда, откуда нажали: в карточку или в ту же вкладку списка."""
    if text(request.form, "back") == "list":
        return redirect(url_for("campaign.index", segment=text(request.form, "segment") or None,
                                view=text(request.form, "view") or None))
    return redirect(url_for("campaign.show", contact_id=contact_id))


def _local_date(value: str) -> datetime | None:
    """«2026-11-13» из поля даты → начало этого дня по часам школы, в UTC."""
    try:
        day = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None
    try:
        zone = ZoneInfo(config().timezone)
    except Exception:  # noqa: BLE001 - кривое имя зоны не повод падать
        zone = ZoneInfo("Asia/Almaty")
    return datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC)
