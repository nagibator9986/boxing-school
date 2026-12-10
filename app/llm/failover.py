"""Два провайдера модели: основной и запасной на случай его отказа.

Владелец 10.12.2026 переключил бота с Gemini (кончились деньги) на Mercury. Ключ Gemini
остался: пополнят счёт — он снова пригодится, и не только при возврате. Если основной
провайдер отказал целиком (деньги, ключ, сервис лежит), ход отдаётся запасному, и клиент
получает обычный ответ вместо «у меня технический сбой».

Граница: только пока основной не вызвал ни одного инструмента. Инструменты пишут в базу —
запись на пробное, перенос, отправка материалов; повторить ход вторым провайдером после
них значило бы записать ребёнка дважды. Таймаут тоже не передаётся: бюджет ожидания
клиента уже потрачен, и честная заглушка с рабочим номером быстрее второй попытки.
"""

from __future__ import annotations

from typing import Any

from app.logging_conf import get_logger
from app.types import (
    Language,
    LeadDraft,
    LLMBlockedError,
    LLMError,
    LLMRequest,
    LLMResponse,
    LLMTimeoutError,
    LLMToolLoopError,
    LLMUsage,
    ToolExecutor,
    ToolResult,
)

log = get_logger(__name__)

__all__ = ["FailoverLLMClient"]

#: Отказы, после которых второй провайдер не поможет или не успеет.
_NOT_HANDED_OVER = (LLMTimeoutError, LLMBlockedError, LLMToolLoopError)


class FailoverLLMClient:
    """Контракт :class:`app.llm.client.LLMClient` поверх двух клиентов."""

    def __init__(self, primary: Any, secondary: Any, *, primary_name: str, secondary_name: str) -> None:
        self.primary = primary
        self.secondary = secondary
        self._names = (primary_name, secondary_name)

    async def generate(self, req: LLMRequest, executor: ToolExecutor) -> LLMResponse:
        used_tools = False

        async def tracked(name: str, args: dict[str, Any]) -> ToolResult:
            nonlocal used_tools
            used_tools = True
            return await executor(name, args)

        try:
            return await self.primary.generate(req, tracked)
        except _NOT_HANDED_OVER:
            raise
        except LLMError as exc:
            if used_tools:
                raise
            first = exc
        log.warning("llm_failover", what="generate", frm=self._names[0], to=self._names[1], code=first.code)
        try:
            response = await self.secondary.generate(req, executor)
        except Exception as exc:  # noqa: BLE001 - наружу идёт отказ основного: чинить надо его
            log.warning("llm_failover_failed", what="generate", to=self._names[1], error=getattr(exc, "code", type(exc).__name__))
            raise first from exc
        return response.model_copy(update={"fallback_used": True})

    async def extract_lead(self, transcript: str, *, lang: Language) -> tuple[LeadDraft, LLMUsage]:
        try:
            return await self.primary.extract_lead(transcript, lang=lang)
        except _NOT_HANDED_OVER:
            raise
        except LLMError as exc:
            log.warning("llm_failover", what="extract_lead", frm=self._names[0], to=self._names[1], code=exc.code)
            try:
                return await self.secondary.extract_lead(transcript, lang=lang)
            except Exception as inner:  # noqa: BLE001
                raise exc from inner

    async def warmup(self) -> None:
        # Одной строкой в журнале запуска: кто отвечает клиентам и кто подхватит.
        log.info("llm_providers", primary=self._names[0], secondary=self._names[1])
        await self.primary.warmup()
        try:
            await self.secondary.warmup()
        except Exception as exc:  # noqa: BLE001 - запасной не имеет права ронять запуск
            log.warning("llm_failover_warmup_failed", provider=self._names[1], error=type(exc).__name__)

    async def aclose(self) -> None:
        for client in (self.primary, self.secondary):
            try:
                await client.aclose()
            except Exception as exc:  # noqa: BLE001
                log.warning("llm_close_failed", error=type(exc).__name__)
