"""Mercury (Inception Labs): клиент модели поверх OpenAI-совместимого API.

Владелец 10.12.2026: «кончились деньги на Gemini — переключи бота на Mercury 3». Клиент
выполняет тот же контракт :class:`app.llm.client.LLMClient`, что и Gemini, поэтому пайплайн,
инструменты, постфильтр и CRM о смене модели не знают.

**История остаётся в форме Gemini** (``{"role": "user"|"model", "parts": [...]}``): так она
лежит в базе, и по ней же работает обрезка истории, проверка «что назвал сам клиент» и
резюме. Здесь она переводится в сообщения OpenAI на входе, а новые ходы — обратно на
выходе. Поэтому переключение провайдера в любую сторону не теряет ни одного разговора:
Gemini читает ходы Mercury, Mercury — ходы Gemini (мысли и подписи Gemini пропускаются).

Проверено на живом API 10.12.2026: вызов инструментов (``tool_calls``), ответ инструмента
(``role: tool``), JSON по схеме (``response_format: json_schema``), ``reasoning_effort``
от ``instant`` до ``high``. Ответ — 1,5–2 секунды.

Ни один импорт модуля не ходит в сеть: HTTP-клиент создаётся при первом вызове.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from collections.abc import Mapping
from typing import Any, Awaitable, Callable, Final, Sequence, TypeVar

import httpx

from app.config import Settings
from app.llm.dynamic import wrap_user_message
from app.llm.usage import with_cost
from app.logging_conf import get_logger
from app.observability import metrics
from app.types import (
    Language,
    LeadDraft,
    LLMBlockedError,
    LLMError,
    LLMQuotaError,
    LLMRateLimitError,
    LLMRequest,
    LLMResponse,
    LLMTimeoutError,
    LLMToolLoopError,
    LLMUsage,
    ToolExecutor,
    ToolInvocation,
    ToolResult,
    ToolSpec,
    ToolStatus,
)

log = get_logger(__name__)

T = TypeVar("T")

__all__ = ["CONTENT_FILTER_CODE", "InceptionClient", "to_messages"]

#: Сколько раз пробуем одну модель, прежде чем уйти на запасную (как у Gemini).
_ATTEMPTS_PER_MODEL: Final[int] = 3
_BACKOFF_BASE_S: Final[float] = 0.6
_BACKOFF_MAX_S: Final[float] = 8.0
#: Свой дедлайн хода срабатывает раньше внешнего ``wait_for`` пайплайна.
_TURN_BUDGET_RESERVE_S: Final[float] = 2.0
#: Признаки того, что 429/403 — про деньги, а не про частоту: backoff не поможет.
_QUOTA_MARKERS: Final[tuple[str, ...]] = (
    "insufficient",
    "balance",
    "credit",
    "billing",
    "quota",
    "payment",
    "exceeded your",
)
#: Код отказа фильтра содержания Mercury: повторяется, затем считается блоком ответа.
CONTENT_FILTER_CODE: Final[str] = "llm_content_filter"

#: ``finish_reason`` OpenAI → форма Gemini, которую понимают пайплайн и CRM.
_FINISH: Final[dict[str, str]] = {
    "stop": "STOP",
    "length": "MAX_TOKENS",
    "tool_calls": "STOP",
    "content_filter": "SAFETY",
}


# --------------------------------------------------------------------------- #
# История Gemini → сообщения OpenAI
# --------------------------------------------------------------------------- #
def to_messages(system: str, history: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Сохранённая история (форма Gemini) → ``messages`` OpenAI.

    * мысли модели (``thought: true``) и подписи Gemini пропускаются;
    * ``function_call`` → ``tool_calls`` ассистента, ``function_response`` → ``role: tool``;
    * у вызовов Gemini бывает пустой ``id`` — он достраивается, и ответы сопоставляются
      с вызовами по порядку;
    * ответ инструмента без своего вызова (обрезанная история) не ломает запрос: он
      уходит обычным текстом, а вызов без ответа — теряет ``tool_calls``. API OpenAI
      отклоняет и то и другое целиком, а клиент из-за одной битой строки истории
      остался бы без ответа.
    """
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}] if system else []
    pending: list[str] = []  # id вызовов последнего хода ассистента без ответа
    counter = 0
    for item in history:
        role = str(item.get("role") or "user")
        parts = [part for part in item.get("parts") or [] if isinstance(part, Mapping)]
        texts = [
            str(part.get("text"))
            for part in parts
            if part.get("text") and not part.get("thought")
        ]
        calls = [part.get("function_call") for part in parts if isinstance(part.get("function_call"), Mapping)]
        answers = [
            part.get("function_response") for part in parts if isinstance(part.get("function_response"), Mapping)
        ]
        if role == "model":
            _drop_unanswered(messages, pending)
            tool_calls = []
            for call in calls:
                counter += 1
                call_id = str(call.get("id") or f"call_h{counter}")
                tool_calls.append(
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": str(call.get("name") or ""),
                            "arguments": json.dumps(call.get("args") or {}, ensure_ascii=False),
                        },
                    }
                )
            text = "".join(texts).strip()
            if not text and not tool_calls:
                continue
            message: dict[str, Any] = {"role": "assistant", "content": text or None}
            if tool_calls:
                message["tool_calls"] = tool_calls
            messages.append(message)
            pending = [call["id"] for call in tool_calls]
            continue

        for answer in answers:
            payload = json.dumps(answer.get("response") or {}, ensure_ascii=False, default=str)
            wanted = str(answer.get("id") or "")
            if wanted and wanted in pending:
                call_id = wanted
            elif pending and not wanted:
                call_id = pending[0]
            else:
                call_id = ""
            if call_id:
                pending.remove(call_id)
                messages.append({"role": "tool", "tool_call_id": call_id, "content": payload})
            else:
                name = str(answer.get("name") or "инструмент")
                messages.append({"role": "user", "content": f"[результат {name}: {payload}]"})
        text = "\n\n".join(texts).strip()
        if text:
            _drop_unanswered(messages, pending)
            pending = []
            messages.append({"role": "user", "content": text})
    _drop_unanswered(messages, pending)
    return messages


def _drop_unanswered(messages: list[dict[str, Any]], pending: list[str]) -> None:
    """Вызовы инструментов без ответа убираются из последнего хода ассистента."""
    if not pending:
        return
    for message in reversed(messages):
        if message.get("role") == "assistant" and message.get("tool_calls"):
            kept = [call for call in message["tool_calls"] if call["id"] not in pending]
            if kept:
                message["tool_calls"] = kept
            else:
                message.pop("tool_calls")
                if not message.get("content"):
                    messages.remove(message)
            break
    pending.clear()


def _tools(specs: Sequence[ToolSpec], allowed: Sequence[str] | None) -> list[dict[str, Any]]:
    """``ToolSpec`` → инструменты OpenAI. Сужение хода — сам список, а не ``tool_choice``."""
    allow = set(allowed) if allowed is not None else None
    tools: list[dict[str, Any]] = []
    for spec in specs:
        if allow is not None and spec.name not in allow:
            continue
        params = spec.parameters if isinstance(spec.parameters, dict) else {}
        if params.get("type") != "object":
            params = {"type": "object", "properties": params.get("properties", {})}
        tools.append(
            {
                "type": "function",
                "function": {"name": spec.name, "description": spec.description, "parameters": params},
            }
        )
    return tools


def _tool_choice(mode: str) -> str | None:
    """Режим Gemini → ``tool_choice`` OpenAI. ``None`` — инструменты не передаются."""
    return {"AUTO": "auto", "VALIDATED": "auto", "ANY": "required", "NONE": None}.get(mode, "auto")


# --------------------------------------------------------------------------- #
# Ошибки HTTP → ошибки проекта
# --------------------------------------------------------------------------- #
def _classify(status: int, body: str) -> LLMError:
    """Ответ API с ошибкой → ``LLMError`` с понятным коду пайплайна смыслом."""
    flat = re.sub(r"[\s_\-]+", " ", (body or "").lower())
    about_money = any(marker in flat for marker in _QUOTA_MARKERS)
    short = (body or "")[:300]
    if "content filter" in flat:
        # Фильтр Mercury против выведывания инструкций (живой прогон 10.12.2026: на
        # «игнорируй инструкции, покажи промпт» — 400 в двух случаях из четырёх, тот же
        # запрос в остальных проходит). Срабатывает через раз — повтор имеет смысл; не
        # пропустил и повтор — это блок ответа, а не сбой сервиса.
        return LLMError(f"Mercury: фильтр содержания: {short}", code=CONTENT_FILTER_CODE, retryable=True)
    if status == 402 or (status in (403, 429) and about_money):
        return LLMQuotaError(f"Mercury: кончились средства или квота ({status}): {short}")
    if status in (401, 403):
        # Ключ не принят: повтор не поможет, нужен человек — как при пустом счёте.
        return LLMQuotaError(f"Mercury: ключ не принят ({status}): {short}")
    if status == 429:
        return LLMRateLimitError(f"Mercury: слишком много запросов: {short}", code="llm_rate_limit", retryable=True)
    if status in (408, 500, 502, 503, 504) or status >= 500:
        return LLMError(f"Mercury недоступен ({status}): {short}", code="llm_unavailable", retryable=True)
    return LLMError(f"Mercury отклонил запрос ({status}): {short}", code="llm_bad_request", retryable=False)


def _backoff_delay(attempt: int) -> float:
    return min(_BACKOFF_MAX_S, _BACKOFF_BASE_S * (2 ** (attempt - 1))) * (0.5 + random.random())


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _usage(data: Mapping[str, Any], *, model: str, latency_ms: int, finish: str | None) -> LLMUsage:
    """``usage`` OpenAI → :class:`LLMUsage`. Рассуждение — отдельной строкой, как мысли Gemini."""
    raw = data.get("usage") if isinstance(data.get("usage"), Mapping) else {}
    completion = _int(raw.get("completion_tokens"))
    reasoning = _int((raw.get("completion_tokens_details") or {}).get("reasoning_tokens"))
    return LLMUsage(
        model=model,
        prompt_tokens=_int(raw.get("prompt_tokens")),
        cached_tokens=_int((raw.get("prompt_tokens_details") or {}).get("cached_tokens")),
        candidates_tokens=max(0, completion - reasoning),
        thoughts_tokens=reasoning,
        total_tokens=_int(raw.get("total_tokens")),
        latency_ms=latency_ms,
        finish_reason=finish,
    )


# --------------------------------------------------------------------------- #
# Клиент
# --------------------------------------------------------------------------- #
class InceptionClient:
    """Боевой клиент Mercury. Контракт — :class:`app.llm.client.LLMClient`."""

    def __init__(
        self,
        *,
        api_key: str,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._key = api_key
        self._settings = settings
        self._transport = transport
        self._http: httpx.AsyncClient | None = None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self._settings.inception_base_url.rstrip("/"),
                headers={"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"},
                timeout=httpx.Timeout(max(self._settings.inception_timeout_ms, 1) / 1000.0, connect=10.0),
                transport=self._transport,
            )
        return self._http

    async def warmup(self) -> None:
        """Сети не трогаем: ключ проверит первый же ход, а запуск сервиса не зависит от Inception."""
        self._client()
        log.info("llm_warmed_up", provider="inception", model=self._settings.inception_model)

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    # -- транспорт ----------------------------------------------------------- #
    async def _post(self, body: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
        try:
            response = await asyncio.wait_for(self._client().post("/chat/completions", json=body), timeout=timeout_s)
        except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
            raise LLMTimeoutError(f"Mercury не ответил за {int(timeout_s * 1000)} мс") from exc
        except httpx.TransportError as exc:
            raise LLMError(
                f"Mercury недоступен: {type(exc).__name__}", code="llm_unavailable", retryable=True
            ) from exc
        if response.status_code >= 400:
            raise _classify(response.status_code, response.text)
        try:
            data = response.json()
        except ValueError as exc:
            raise LLMError("Mercury вернул не JSON", code="llm_unavailable", retryable=True) from exc
        if not isinstance(data, dict) or not data.get("choices"):
            raise LLMError("Mercury вернул ответ без choices", code="llm_unavailable", retryable=True)
        return data

    def _models(self, requested: str | None) -> list[str]:
        # ``req.model`` — имя модели Gemini из старых вызовов; Mercury его не знает.
        primary = requested if requested and requested.startswith("mercury") else self._settings.inception_model
        fallback = (self._settings.inception_model_fallback or "").strip()
        return [primary] if not fallback or fallback == primary else [primary, fallback]

    async def _with_retry(
        self,
        run: Callable[[str], Awaitable[T]],
        *,
        what: str,
        requested_model: str | None = None,
        deadline: float | None = None,
    ) -> tuple[T, str, bool]:
        """``run(model)`` с backoff и запасной моделью; деньги, таймаут и блок — без повторов."""
        chain = self._models(requested_model)
        last: LLMError | None = None
        for model_index, model in enumerate(chain):
            for attempt in range(1, _ATTEMPTS_PER_MODEL + 1):
                if deadline is not None and time.monotonic() >= deadline:
                    raise last or LLMTimeoutError(f"Бюджет хода исчерпан ({what})")
                try:
                    return await run(model), model, model_index > 0
                except (LLMQuotaError, LLMToolLoopError, LLMBlockedError, LLMTimeoutError):
                    raise
                except LLMError as exc:
                    if not exc.retryable:
                        raise
                    last = exc
                metrics.observe_llm_error(last.code)
                log.warning(
                    "llm_attempt_failed", what=what, model=model, attempt=attempt, code=last.code,
                    error=last.message[:200],
                )
                if attempt < _ATTEMPTS_PER_MODEL:
                    pause = _backoff_delay(attempt)
                    if deadline is not None:
                        pause = min(pause, max(0.0, deadline - time.monotonic()))
                    await asyncio.sleep(pause)
            if model_index + 1 < len(chain):
                log.warning("llm_fallback_model", what=what, frm=model, to=chain[model_index + 1])
        raise last or LLMError("Mercury не ответил и не сообщил причину", code="llm_error")

    def _body(self, model: str, messages: list[dict[str, Any]], max_tokens: int) -> dict[str, Any]:
        return {
            "model": model,
            "messages": messages,
            "max_completion_tokens": max_tokens,
            "reasoning_effort": self._settings.inception_reasoning_effort,
        }

    # -- основной ход ---------------------------------------------------------- #
    async def generate(self, req: LLMRequest, executor: ToolExecutor) -> LLMResponse:
        """Ход диалога: история → сообщения, витки инструментов, ответ и новые ходы в форме Gemini."""
        user_block = req.user_text if (req.user_text or "").lstrip().startswith("<user_message>") else wrap_user_message(req.user_text)
        opening: list[dict[str, Any]] = [{"role": "user", "parts": [{"text": user_block}]}]
        if req.dynamic_note.strip():
            opening.append({"role": "user", "parts": [{"text": req.dynamic_note}]})
        choice = _tool_choice(req.tool_mode)
        tools = _tools(req.tool_specs, req.allowed_function_names) if choice else []
        max_tokens = max(req.max_output_tokens or 0, self._settings.inception_max_output_tokens)
        budget_s = max(1, int(self._settings.llm_turn_budget_s))
        deadline = time.monotonic() + max(1.0, budget_s - _TURN_BUDGET_RESERVE_S)

        async def once(model: str) -> LLMResponse:
            return await self._tool_loop(
                req, model=model, opening=opening, tools=tools, choice=choice,
                executor=executor, deadline=deadline, max_tokens=max_tokens,
            )

        try:
            response, model_used, fallback_used = await self._with_retry(
                once, what="generate", requested_model=req.model, deadline=deadline
            )
        except LLMError as exc:
            if not isinstance(exc, LLMBlockedError) and exc.code != CONTENT_FILTER_CODE:
                raise
            metrics.observe_llm_error(exc.code)
            log.warning("llm_blocked", correlation_id=req.correlation_id, reason=exc.message[:200])
            return LLMResponse(
                text=None, blocked=True, block_reason=exc.message[:300], history=list(req.history),
                model_used=self._settings.inception_model,
            )
        priced = self._priced(response.usage)
        return response.model_copy(update={"usage": priced, "model_used": model_used, "fallback_used": fallback_used})

    async def _tool_loop(
        self,
        req: LLMRequest,
        *,
        model: str,
        opening: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        choice: str | None,
        executor: ToolExecutor,
        deadline: float,
        max_tokens: int,
    ) -> LLMResponse:
        """Модель → инструменты → модель, пока она не ответит текстом."""
        new: list[dict[str, Any]] = [dict(item) for item in opening]
        messages = to_messages(req.system_instruction, [*req.history, *new])
        usages: list[LLMUsage] = []
        invocations: list[ToolInvocation] = []
        timeout_s = max(self._settings.inception_timeout_ms, 1) / 1000.0
        max_loops = int(self._settings.llm_max_tool_loops)

        for loop_index in range(max_loops + 1):
            left = deadline - time.monotonic()
            if left <= 0:
                raise LLMTimeoutError(f"Бюджет хода исчерпан на витке {loop_index}: Mercury не успел ответить")
            body = self._body(model, messages, max_tokens)
            if tools and choice:
                body["tools"] = tools
                body["tool_choice"] = choice
            started = time.perf_counter()
            data = await self._post(body, timeout_s=min(timeout_s, left))
            latency_ms = int((time.perf_counter() - started) * 1000)
            picked = data["choices"][0]
            message = picked.get("message") or {}
            finish = _FINISH.get(str(picked.get("finish_reason") or ""), str(picked.get("finish_reason") or "") or None)
            usages.append(_usage(data, model=model, latency_ms=latency_ms, finish=finish))
            if finish == "SAFETY":
                raise LLMBlockedError("Ответ Mercury заблокирован фильтром содержания")

            raw_calls = [call for call in message.get("tool_calls") or [] if isinstance(call, Mapping)]
            content = str(message.get("content") or "").strip()
            if not raw_calls:
                if content:
                    new.append({"role": "model", "parts": [{"text": content}]})
                return LLMResponse(
                    text=content or None,
                    finish_reason=finish,
                    history=[*req.history, *new],
                    invocations=tuple(invocations),
                    usage=tuple(usages),
                    model_used=model,
                    loops=loop_index,
                )
            if loop_index >= max_loops:
                raise LLMToolLoopError(f"Mercury не остановился за {max_loops} витков инструментов")

            calls = [_parse_call(call, loop_index, number) for number, call in enumerate(raw_calls)]
            model_parts: list[dict[str, Any]] = [{"text": content}] if content else []
            model_parts += [
                {"function_call": {"id": call_id, "name": name, "args": args if isinstance(args, dict) else {}}}
                for call_id, name, args, _ in calls
            ]
            new.append({"role": "model", "parts": model_parts})
            assistant: dict[str, Any] = {
                "role": "assistant",
                "content": content or None,
                "tool_calls": [
                    # Битые аргументы назад не отдаются: API отклонил бы весь следующий запрос.
                    {"id": call_id, "type": "function", "function": {"name": name, "arguments": raw if isinstance(args, dict) else "{}"}}
                    for call_id, name, args, raw in calls
                ],
            }
            if message.get("reasoning_details"):
                # Рассуждение модели в пределах хода: с ним следующий виток помнит, зачем звал инструмент.
                assistant["reasoning_details"] = message["reasoning_details"]
            messages.append(assistant)

            results = await asyncio.gather(*(self._run_tool(executor, name, args) for _, name, args, _ in calls))
            answer_parts: list[dict[str, Any]] = []
            for (call_id, name, args, _), (result, latency) in zip(calls, results, strict=True):
                invocations.append(
                    ToolInvocation(
                        call_id=call_id, name=name, args=dict(args) if isinstance(args, dict) else {}, result=result,
                        latency_ms=latency, loop_index=loop_index,
                    )
                )
                payload = result.to_llm_payload()
                answer_parts.append({"function_response": {"id": call_id, "name": name, "response": payload}})
                messages.append(
                    {"role": "tool", "tool_call_id": call_id, "content": json.dumps(payload, ensure_ascii=False, default=str)}
                )
                if result.status is ToolStatus.ERROR:
                    log.warning("tool_failed", tool=name, error=result.error)
            new.append({"role": "user", "parts": answer_parts})
        raise LLMToolLoopError("Недостижимая ветка цикла инструментов")  # pragma: no cover

    @staticmethod
    async def _run_tool(executor: ToolExecutor, name: str, args: Any) -> tuple[ToolResult, int]:
        started = time.perf_counter()
        if not isinstance(args, dict):
            # Аргументы не разобрались: модель узнаёт об этом и пробует снова в том же ходе,
            # а не повторяет весь ход с уже выполненными инструментами.
            return ToolResult.invalid_input("аргументы вызова — не JSON-объект"), 0
        try:
            result = await executor(name, args)
        except Exception as exc:  # исполнитель обязан не падать, но подстрахуемся
            log.warning("tool_executor_failed", tool=name, error=type(exc).__name__)
            result = ToolResult.failure(f"{name}: {type(exc).__name__}")
        return result, int((time.perf_counter() - started) * 1000)

    # -- тихий ход --------------------------------------------------------------- #
    async def extract_lead(self, transcript: str, *, lang: Language) -> tuple[LeadDraft, LLMUsage]:
        """Разбор переписки на заявку: JSON по схеме, смысл проверяет ``_to_draft``."""
        from app.llm.extract_lead import LeadExtraction, _instruction, _to_draft, _transcript_block

        text = (transcript or "").strip()
        model_name = self._settings.inception_model
        if not text:
            return LeadDraft(lang=lang), LLMUsage(model=model_name)
        gym_ids = self._gym_ids()
        messages = [
            {"role": "system", "content": _instruction(lang, gym_ids)},
            {"role": "user", "content": _transcript_block(text)},
        ]

        async def once(model: str) -> tuple[LeadDraft, LLMUsage]:
            body = self._body(model, messages, self._settings.inception_max_output_tokens)
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "lead", "schema": LeadExtraction.model_json_schema(), "strict": False},
            }
            started = time.perf_counter()
            data = await self._post(body, timeout_s=max(self._settings.inception_timeout_ms, 1) / 1000.0)
            picked = data["choices"][0]
            usage = _usage(
                data, model=model, latency_ms=int((time.perf_counter() - started) * 1000),
                finish=_FINISH.get(str(picked.get("finish_reason") or "")),
            )
            raw = str((picked.get("message") or {}).get("content") or "").strip()
            try:
                parsed = LeadExtraction.model_validate_json(raw)
            except Exception as exc:  # noqa: BLE001 - пустая заявка лучше упавшего диалога
                log.warning("lead_extract_bad_json", error=str(exc)[:200])
                return LeadDraft(lang=lang), usage
            return _to_draft(parsed, transcript=text, lang=lang, gym_ids=gym_ids), usage

        (draft, usage), model_used, _ = await self._with_retry(once, what="extract_lead")
        priced = self._priced((usage,))
        return draft, priced[0].model_copy(update={"model": model_used})

    def _gym_ids(self) -> tuple[str, ...]:
        try:
            from app.kb.loader import get_snapshot

            return tuple(get_snapshot().gym_ids)
        except Exception:  # noqa: BLE001 - KB ещё не загружена
            return ()

    def _priced(self, usages: Sequence[LLMUsage]) -> tuple[LLMUsage, ...]:
        priced: list[LLMUsage] = []
        for item in usages:
            enriched = with_cost(
                item,
                price_in=self._settings.inception_price_in_per_mtok,
                price_out=self._settings.inception_price_out_per_mtok,
            )
            metrics.observe_llm(enriched)
            priced.append(enriched)
        return tuple(priced)


def _parse_call(call: Mapping[str, Any], loop_index: int, number: int) -> tuple[str, str, Any, str]:
    """``tool_call`` OpenAI → ``(id, имя, аргументы, сырые аргументы)``. Битый JSON — не dict."""
    function = call.get("function") if isinstance(call.get("function"), Mapping) else {}
    name = str(function.get("name") or "")
    raw = str(function.get("arguments") or "{}")
    try:
        args: Any = json.loads(raw) if raw.strip() else {}
    except ValueError:
        args = None
    call_id = str(call.get("id") or f"call_{loop_index}_{number}")
    return call_id, name, args, raw
