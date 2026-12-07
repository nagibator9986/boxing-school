"""Проход «бота вернули — ответить на висящее» (07.12.2026).

Кнопка «Вернуть бота» живёт в CRM — синхронном Flask, который до пайплайна не
дотягивается: он лишь снимает паузу в базе. Этот проход раз в полминуты находит
диалоги, куда человек только что вернул бота, и отвечает на сообщения клиента,
оставшиеся без ответа (:func:`app.core.pipeline.answer_after_resume`). Пустой проход —
один запрос к маленькой таблице пауз.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from app.logging_conf import get_logger

log = get_logger(__name__)

__all__ = ["resume_answer_cron"]


async def resume_answer_cron(ctx: dict[str, Any]) -> None:
    """Раз в полминуты: ответить в диалогах, куда только что вернули бота."""
    from app.core import pipeline, resume_answer

    deps = ctx.get("deps")
    if deps is None:
        raise RuntimeError("В контексте воркера нет PipelineDeps: не отработал startup")
    started = time.perf_counter()
    try:
        async with deps.sessionmaker() as db:
            due = await resume_answer.human_resumes(db, now=datetime.now(tz=timezone.utc))
    except Exception as exc:  # noqa: BLE001 - следующий проход через полминуты
        log.warning("resume_answer_scan_failed", error=type(exc).__name__)
        return
    answered = 0
    for conv_id, resumed_at in due:
        try:
            decision = await pipeline.answer_after_resume(deps, conv_id, resumed_at=resumed_at)
        except Exception as exc:  # noqa: BLE001 - один диалог не останавливает остальные
            log.warning("resume_answer_conv_failed", error=type(exc).__name__)
            continue
        answered += decision is not None
    if answered:
        log.info(
            "resume_answer_pass",
            answered=answered,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
        )
