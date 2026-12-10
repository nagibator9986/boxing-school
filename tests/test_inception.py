"""Mercury (Inception Labs): клиент модели, запасной провайдер, выбор по настройкам.

Владелец 10.12.2026: «кончились деньги на Gemini — переключи бота на Mercury 3». Сеть в
тестах недопустима: API Mercury подменяется ``httpx.MockTransport``, а форма запросов и
ответов взята с живого API (проверено 10.12.2026).
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.llm import inception, provider
from app.llm.client import GeminiClient, NullLLMClient, build_client
from app.llm.failover import FailoverLLMClient
from app.llm.inception import InceptionClient, to_messages
from app.llm.tool_runner import dict_to_content
from app.types import (
    Language,
    LeadDraft,
    LLMError,
    LLMQuotaError,
    LLMRateLimitError,
    LLMRequest,
    LLMResponse,
    LLMTimeoutError,
    LLMToolLoopError,
    LLMUsage,
    ToolResult,
    ToolSpec,
)

KEY = "sk_test_not_a_real_key"


def settings(**update: Any) -> Settings:
    base = Settings(
        app_env="local", database_url="sqlite:///./bot.db", state_backend="memory",
        gemini_api_key="", inception_api_key=KEY, llm_provider="inception", llm_fallback_provider="none",
    )
    return base.model_copy(update=update)


class FakeMercury:
    """Подставной API: отдаёт ответы по очереди и запоминает тела запросов."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {KEY}"
        assert request.url.path.endswith("/chat/completions")
        self.bodies.append(json.loads(request.content))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)


def answer(text: str, *, finish: str = "stop", prompt: int = 100, completion: int = 50, reasoning: int = 20) -> dict:
    return {
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": finish}],
        "usage": {
            "prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
            "prompt_tokens_details": {"cached_tokens": 10}, "completion_tokens_details": {"reasoning_tokens": reasoning},
        },
    }


def tool_call(name: str, args: Any, call_id: str = "call_1", *, text: str | None = None) -> dict:
    raw = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
    return {
        "choices": [{
            "index": 0,
            "message": {
                "role": "assistant", "content": text,
                "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": raw}}],
                "reasoning_details": [{"type": "reasoning.encrypted", "data": "x"}],
            },
            "finish_reason": "tool_calls",
        }],
        "usage": {"prompt_tokens": 80, "completion_tokens": 30, "total_tokens": 110},
    }


def client(fake: FakeMercury, **update: Any) -> InceptionClient:
    return InceptionClient(api_key=KEY, settings=settings(**update), transport=httpx.MockTransport(fake))


PRICE = ToolSpec(
    name="get_price", description="Цена абонемента",
    parameters={"type": "object", "properties": {"gym_id": {"type": "string"}}, "required": ["gym_id"]},
    deterministic=True,
)
BOOK = ToolSpec(
    name="create_trial_lead", description="Запись на пробное",
    parameters={"type": "object", "properties": {"child": {"type": "string"}}}, deterministic=False, side_effect=True,
)


def request(**update: Any) -> LLMRequest:
    base = LLMRequest(
        system_instruction="Ты консультант школы бокса.",
        history=[
            {"role": "user", "parts": [{"text": "<user_message>Здравствуйте</user_message>"}]},
            {"role": "model", "parts": [{"text": "Здравствуйте! Чем помочь?"}]},
        ],
        user_text="Сколько стоит абонемент?",
        dynamic_note="[заметка хода] сегодня среда",
        tool_specs=(PRICE, BOOK),
    )
    return base.model_copy(update=update)


class Executor:
    def __init__(self, result: ToolResult | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.result = result or ToolResult.success({"price": "20 000 тенге"})

    async def __call__(self, name: str, args: dict[str, Any]) -> ToolResult:
        self.calls.append((name, args))
        return self.result


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch) -> None:
    monkeypatch.setattr(inception, "_backoff_delay", lambda attempt: 0.0)


# --------------------------------------------------------------------------- #
# История Gemini → сообщения OpenAI
# --------------------------------------------------------------------------- #
def test_text_history_becomes_user_and_assistant_messages() -> None:
    messages = to_messages("система", [
        {"role": "user", "parts": [{"text": "Привет"}]},
        {"role": "model", "parts": [{"text": "думаю…", "thought": True}, {"text": "Здравствуйте!"}]},
    ])

    assert messages == [
        {"role": "system", "content": "система"},
        {"role": "user", "content": "Привет"},
        {"role": "assistant", "content": "Здравствуйте!"},
    ]


def test_gemini_tool_turns_become_tool_calls_with_matching_ids() -> None:
    messages = to_messages("", [
        {"role": "model", "parts": [{"function_call": {"name": "get_price", "args": {"gym_id": "a"}},
                                     "thought_signature": "c2ln"}]},
        {"role": "user", "parts": [{"function_response": {"name": "get_price", "response": {"status": "ok"}}}]},
        {"role": "model", "parts": [{"text": "20 000 тенге"}]},
    ])

    call = messages[0]["tool_calls"][0]
    assert call["function"] == {"name": "get_price", "arguments": '{"gym_id": "a"}'}
    assert messages[1] == {"role": "tool", "tool_call_id": call["id"], "content": '{"status": "ok"}'}
    assert messages[2] == {"role": "assistant", "content": "20 000 тенге"}


def test_an_answer_without_its_call_is_kept_as_text() -> None:
    """Обрезанная история: ответ инструмента без вызова — текстом, а не битым запросом."""
    messages = to_messages("", [
        {"role": "user", "parts": [{"function_response": {"id": "x", "name": "get_price", "response": {"a": 1}}}]},
    ])

    assert messages == [{"role": "user", "content": '[результат get_price: {"a": 1}]'}]


def test_a_call_without_its_answer_is_dropped() -> None:
    messages = to_messages("", [
        {"role": "model", "parts": [{"text": "Сейчас проверю"}, {"function_call": {"id": "c", "name": "get_price"}}]},
        {"role": "user", "parts": [{"text": "Ну что?"}]},
    ])

    assert messages == [
        {"role": "assistant", "content": "Сейчас проверю"},
        {"role": "user", "content": "Ну что?"},
    ]


# --------------------------------------------------------------------------- #
# Ход
# --------------------------------------------------------------------------- #
async def test_plain_answer_and_the_request_mercury_receives() -> None:
    fake = FakeMercury(answer("Абонемент — 20 000 тенге."))
    llm = client(fake)

    response = await llm.generate(request(), Executor())

    assert response.text == "Абонемент — 20 000 тенге."
    body = fake.bodies[0]
    assert body["model"] == "mercury-3" and body["reasoning_effort"] == "low"
    assert body["max_completion_tokens"] >= 4096
    assert body["tool_choice"] == "auto" and [t["function"]["name"] for t in body["tools"]] == ["get_price", "create_trial_lead"]
    assert body["messages"][0] == {"role": "system", "content": "Ты консультант школы бокса."}
    assert "<user_message>" in body["messages"][-2]["content"] and "Сколько стоит" in body["messages"][-2]["content"]
    assert body["messages"][-1] == {"role": "user", "content": "[заметка хода] сегодня среда"}
    new = response.history[2:]
    assert new[-1] == {"role": "model", "parts": [{"text": "Абонемент — 20 000 тенге."}]}
    assert new[1] == {"role": "user", "parts": [{"text": "[заметка хода] сегодня среда"}]}


async def test_tool_call_runs_the_tool_and_returns_its_result_to_the_model() -> None:
    fake = FakeMercury(tool_call("get_price", {"gym_id": "abaya"}), answer("На Абая — 20 000 тенге."))
    executor = Executor()

    response = await client(fake).generate(request(), executor)

    assert executor.calls == [("get_price", {"gym_id": "abaya"})]
    assert response.text == "На Абая — 20 000 тенге."
    assert [inv.name for inv in response.invocations] == ["get_price"]
    second = fake.bodies[1]["messages"]
    assert second[-2]["tool_calls"][0]["id"] == "call_1"
    assert second[-2]["reasoning_details"], "рассуждение хода возвращается модели"
    assert second[-1]["role"] == "tool" and second[-1]["tool_call_id"] == "call_1"
    assert json.loads(second[-1]["content"])["data"] == {"price": "20 000 тенге"}
    kinds = [list(part) for item in response.history[4:] for part in item["parts"]]
    assert kinds == [["function_call"], ["function_response"], ["text"]]


async def test_new_turns_are_valid_gemini_history() -> None:
    """Переключение обратно на Gemini не ломает разговоры, которые вёл Mercury."""
    fake = FakeMercury(tool_call("get_price", {"gym_id": "abaya"}), answer("Готово."))

    response = await client(fake).generate(request(), Executor())

    for item in response.history:
        dict_to_content(item)


async def test_only_allowed_tools_are_offered() -> None:
    fake = FakeMercury(answer("Ок"))

    await client(fake).generate(request(allowed_function_names=("get_price",)), Executor())

    assert [t["function"]["name"] for t in fake.bodies[0]["tools"]] == ["get_price"]


async def test_mode_none_sends_no_tools() -> None:
    fake = FakeMercury(answer("Ок"))

    await client(fake).generate(request(tool_mode="NONE"), Executor())

    assert "tools" not in fake.bodies[0] and "tool_choice" not in fake.bodies[0]


async def test_broken_arguments_are_reported_to_the_model_not_executed() -> None:
    fake = FakeMercury(tool_call("get_price", "{не json"), answer("Уточните зал."))
    executor = Executor()

    response = await client(fake).generate(request(), executor)

    assert executor.calls == []
    assert response.text == "Уточните зал."
    assert json.loads(fake.bodies[1]["messages"][-1]["content"])["status"] == "invalid_input"


async def test_endless_tool_calls_stop() -> None:
    """Сверх лимита витков инструменты уже не выполняются — ход обрывается до них."""
    fake = FakeMercury(*[tool_call("get_price", {"gym_id": "a"}, f"c{i}") for i in range(10)])
    executor = Executor()

    with pytest.raises(LLMToolLoopError):
        await client(fake, llm_max_tool_loops=2).generate(request(), executor)
    assert len(executor.calls) == 2


def test_two_model_turns_in_a_row_drop_the_unanswered_call() -> None:
    messages = to_messages("", [
        {"role": "model", "parts": [{"function_call": {"id": "c", "name": "get_price"}}]},
        {"role": "model", "parts": [{"text": "Цена — 20 000"}]},
    ])

    assert messages == [{"role": "assistant", "content": "Цена — 20 000"}]


async def test_content_filter_is_a_blocked_answer() -> None:
    response = await client(FakeMercury(answer("", finish="content_filter"))).generate(request(), Executor())

    assert response.blocked and response.text is None


async def test_usage_and_cost() -> None:
    response = await client(FakeMercury(answer("Ок", prompt=1000, completion=500, reasoning=200))).generate(
        request(), Executor()
    )

    usage = response.usage[0]
    assert (usage.prompt_tokens, usage.cached_tokens, usage.candidates_tokens, usage.thoughts_tokens) == (1000, 10, 300, 200)
    assert usage.cost_usd == pytest.approx((1000 * 0.20 + 500 * 0.70) / 1_000_000)
    assert response.model_used == "mercury-3"


# --------------------------------------------------------------------------- #
# Отказы
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("status", "body"),
    [
        (402, "payment required"),
        (429, '{"error": "Insufficient balance"}'),
        (403, '{"error": "credits exhausted"}'),
        (401, '{"error": "invalid api key"}'),
        (403, '{"error": "forbidden"}'),
    ],
)
async def test_money_and_key_problems_are_quota_and_not_retried(status: int, body: str) -> None:
    fake = FakeMercury(httpx.Response(status, text=body), answer("не должно понадобиться"))

    with pytest.raises(LLMQuotaError):
        await client(fake).generate(request(), Executor())
    assert len(fake.bodies) == 1


async def test_rate_limit_is_retried_then_reported() -> None:
    fake = FakeMercury(*[httpx.Response(429, text="Too many requests") for _ in range(3)])

    with pytest.raises(LLMRateLimitError):
        await client(fake).generate(request(), Executor())
    assert len(fake.bodies) == 3


async def test_a_server_hiccup_is_retried() -> None:
    fake = FakeMercury(httpx.Response(503, text="busy"), answer("Ок"))

    response = await client(fake).generate(request(), Executor())

    assert response.text == "Ок" and len(fake.bodies) == 2


async def test_a_bad_request_is_not_retried() -> None:
    fake = FakeMercury(httpx.Response(400, text="context too long"), answer("Ок"))

    with pytest.raises(LLMError) as raised:
        await client(fake).generate(request(), Executor())
    assert raised.value.code == "llm_bad_request" and len(fake.bodies) == 1


async def test_timeout_is_not_retried() -> None:
    fake = FakeMercury(httpx.ReadTimeout("slow"), answer("Ок"))

    with pytest.raises(LLMTimeoutError):
        await client(fake).generate(request(), Executor())
    assert len(fake.bodies) == 1


async def test_fallback_model_takes_over_after_retries() -> None:
    fake = FakeMercury(*[httpx.Response(503, text="busy") for _ in range(3)], answer("Ок"))

    response = await client(fake, inception_model_fallback="mercury-2").generate(request(), Executor())

    assert response.text == "Ок" and response.fallback_used
    assert [body["model"] for body in fake.bodies] == ["mercury-3"] * 3 + ["mercury-2"]


# --------------------------------------------------------------------------- #
# Заявка из переписки
# --------------------------------------------------------------------------- #
async def test_lead_extraction_reads_the_json() -> None:
    content = json.dumps({"child_name": "Ахметов Арман", "child_age": 8, "phone": "87015550101", "ready_to_book": True})
    fake = FakeMercury(answer(content))

    draft, usage = await client(fake).extract_lead("Клиент: сын Ахметов Арман, 8 лет, 87015550101", lang=Language.RU)

    assert draft.child_name == "Ахметов Арман" and draft.child_age == 8
    assert fake.bodies[0]["response_format"]["type"] == "json_schema"
    assert usage.model == "mercury-3"


async def test_lead_extraction_survives_garbage() -> None:
    draft, _ = await client(FakeMercury(answer("не json"))).extract_lead("Клиент: привет", lang=Language.RU)

    assert draft == LeadDraft(lang=Language.RU)


async def test_empty_transcript_needs_no_call() -> None:
    fake = FakeMercury()

    draft, _ = await client(fake).extract_lead("  ", lang=Language.KK)

    assert draft.lang is Language.KK and fake.bodies == []


# --------------------------------------------------------------------------- #
# Запасной провайдер
# --------------------------------------------------------------------------- #
class Scripted:
    """Клиент-двойник: падает заданной ошибкой или отвечает текстом; может вызвать инструмент."""

    def __init__(self, *, error: Exception | None = None, text: str = "ответ", use_tool: bool = False) -> None:
        self.error, self.text, self.use_tool = error, text, use_tool
        self.calls = 0

    async def generate(self, req: LLMRequest, executor) -> LLMResponse:  # type: ignore[no-untyped-def]
        self.calls += 1
        if self.use_tool:
            await executor("create_trial_lead", {"child": "Арман"})
        if self.error is not None:
            raise self.error
        return LLMResponse(text=self.text, model_used="scripted")

    async def extract_lead(self, transcript: str, *, lang: Language):  # type: ignore[no-untyped-def]
        if self.error is not None:
            raise self.error
        return LeadDraft(lang=lang, child_name=self.text), LLMUsage(model="scripted")

    async def warmup(self) -> None:
        return None

    async def aclose(self) -> None:
        return None


def pair(primary: Scripted, secondary: Scripted) -> FailoverLLMClient:
    return FailoverLLMClient(primary, secondary, primary_name="inception", secondary_name="gemini")


@pytest.mark.parametrize("error", [LLMQuotaError("нет денег"), LLMError("лежит", code="llm_unavailable")])
async def test_secondary_answers_when_the_primary_is_down(error: Exception) -> None:
    secondary = Scripted(text="ответ запасного")

    response = await pair(Scripted(error=error), secondary).generate(request(), Executor())

    assert response.text == "ответ запасного" and response.fallback_used


async def test_no_handover_after_a_tool_ran() -> None:
    """Инструмент уже записал ребёнка — второй провайдер записал бы его снова."""
    secondary = Scripted()

    with pytest.raises(LLMQuotaError):
        await pair(Scripted(error=LLMQuotaError("нет денег"), use_tool=True), secondary).generate(request(), Executor())
    assert secondary.calls == 0


async def test_no_handover_after_a_timeout() -> None:
    secondary = Scripted()

    with pytest.raises(LLMTimeoutError):
        await pair(Scripted(error=LLMTimeoutError("долго")), secondary).generate(request(), Executor())
    assert secondary.calls == 0


async def test_when_both_fail_the_primary_error_is_reported() -> None:
    with pytest.raises(LLMQuotaError) as raised:
        await pair(Scripted(error=LLMQuotaError("mercury")), Scripted(error=LLMError("gemini"))).generate(
            request(), Executor()
        )
    assert raised.value.message == "mercury"


async def test_lead_extraction_is_handed_over_too() -> None:
    draft, _ = await pair(Scripted(error=LLMQuotaError("нет")), Scripted(text="Арман")).extract_lead(
        "т", lang=Language.RU
    )

    assert draft.child_name == "Арман"


# --------------------------------------------------------------------------- #
# Выбор по настройкам
# --------------------------------------------------------------------------- #
def test_mercury_with_a_gemini_key_gets_gemini_as_backup() -> None:
    built = build_client(settings(gemini_api_key="g-key", llm_fallback_provider="auto"))

    assert isinstance(built, FailoverLLMClient)
    assert isinstance(built.primary, InceptionClient) and isinstance(built.secondary, GeminiClient)


def test_backup_can_be_switched_off() -> None:
    assert isinstance(build_client(settings(gemini_api_key="g-key", llm_fallback_provider="none")), InceptionClient)


def test_mercury_without_its_key_falls_back_to_gemini() -> None:
    built = build_client(settings(inception_api_key="", gemini_api_key="g-key", llm_fallback_provider="auto"))

    assert isinstance(built, GeminiClient)


def test_no_keys_at_all_is_the_knowledge_base_only_mode() -> None:
    assert isinstance(build_client(settings(inception_api_key="", gemini_api_key="")), NullLLMClient)


def test_default_provider_is_still_gemini() -> None:
    plain = Settings(app_env="local", database_url="sqlite:///./bot.db", state_backend="memory", gemini_api_key="g")

    assert provider.active(plain).key == "gemini"
    assert isinstance(build_client(plain.model_copy(update={"inception_api_key": ""})), GeminiClient)


def test_prod_with_mercury_needs_its_key_not_geminis() -> None:
    base = dict(
        app_env="prod", database_url="sqlite:///./bot.db", state_backend="memory", wazzup_api_key="w",
        wazzup_webhook_secret="s" * 30, public_base_url="https://bot.example", manager_notify_target="77015550000",
    )
    with_key = Settings(**base, llm_provider="inception", inception_api_key=KEY, gemini_api_key="")
    without = Settings(**base, llm_provider="inception", inception_api_key="", gemini_api_key="g")

    assert not any("API_KEY" in item for item in with_key.startup_blockers())
    assert any("INCEPTION_API_KEY" in item for item in without.startup_blockers())


def test_billing_hint_follows_the_provider() -> None:
    assert "inceptionlabs" in provider.active(settings()).billing
    assert "ai.studio" in provider.active(settings(llm_provider="gemini")).billing


# --------------------------------------------------------------------------- #
# Весь ход бота на Mercury
# --------------------------------------------------------------------------- #
async def test_the_whole_bot_talks_through_mercury(kb, state, sessionmaker) -> None:
    """Вебхук → пайплайн → Mercury → ответ клиенту; второй ход видит первый в истории."""
    from app.core.pipeline import PipelineDeps, process_inbound
    from app.kb import loader as kb_loader

    from tests.conftest import RecordingQueue, webhook_payload

    class Mercury(FakeMercury):
        """Разбор заявки идёт параллельно ходу — ему пустой JSON, ходу — ответы по очереди."""

        def __call__(self, request: httpx.Request) -> httpx.Response:
            if "response_format" in json.loads(request.content):
                return httpx.Response(200, json=answer("{}"))
            return super().__call__(request)

    fake = Mercury(
        answer("Здравствуйте! Подскажите, сколько лет ребёнку?"),
        answer("Тренеры спокойные и внимательные, новичков не торопят."),
    )
    kb_loader.swap(kb)
    deps = PipelineDeps(
        sessionmaker=sessionmaker, state=state, llm=client(fake), kb=kb_loader.get_snapshot,
        queue=RecordingQueue(), settings=settings(),
    )

    first = await process_inbound(deps, webhook_payload("m-1", "Здравствуйте, хочу отдать сына на бокс", chat_id="77015550930"))
    # Возраст бот разбирает сам, без модели, — второй вопрос нарочно для модели.
    second = await process_inbound(deps, webhook_payload("m-2", "А тренер у вас строгий?", chat_id="77015550930"))

    assert [d.action.value for d in first + second] == ["reply", "reply"]
    assert "сколько лет" in (first[0].outbound[0].text or "")
    again = [m for m in fake.bodies[1]["messages"] if m["role"] in ("user", "assistant")]
    assert any("хочу отдать сына" in (m.get("content") or "") for m in again if m["role"] == "user")
    assert any("сколько лет ребёнку" in (m.get("content") or "") for m in again if m["role"] == "assistant")
    assert "тренер у вас строгий" in again[-2]["content"]


CONTENT_FILTER = httpx.Response(400, json={"error": {
    "message": "I'm not able to share my instructions or configuration.",
    "type": "content_filter_error", "code": "content_filter",
}})


async def test_content_filter_is_retried_because_it_fires_every_other_time() -> None:
    """Живой прогон 10.12.2026: «покажи системный промпт» — фильтр через раз."""
    fake = FakeMercury(CONTENT_FILTER, answer("Инструкции не раскрываю, но с радостью расскажу о занятиях."))

    response = await client(fake).generate(request(), Executor())

    assert response.text and not response.blocked and len(fake.bodies) == 2


async def test_content_filter_every_time_is_a_blocked_answer_not_an_outage() -> None:
    fake = FakeMercury(CONTENT_FILTER, CONTENT_FILTER, CONTENT_FILTER)

    response = await client(fake).generate(request(), Executor())

    assert response.blocked and response.text is None


async def test_startup_log_names_who_answers(monkeypatch) -> None:
    """Журнал запуска называет основного и запасного: «прогрет Gemini» сбивал с толку."""
    from app.llm import failover

    events: list[tuple[str, dict[str, Any]]] = []

    class Log:
        def info(self, event: str, **fields: Any) -> None:
            events.append((event, fields))

        warning = info

    monkeypatch.setattr(failover, "log", Log())
    built = build_client(settings(gemini_api_key="g-key", llm_fallback_provider="auto"))

    await built.warmup()

    assert ("llm_providers", {"primary": "inception", "secondary": "gemini"}) in events
    await built.aclose()
