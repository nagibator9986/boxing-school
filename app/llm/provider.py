"""Кто отвечает клиентам: провайдер модели, его ключ и где ему платить.

Владелец 10.12.2026: «кончились деньги на Gemini — переключи бота на Mercury 3». Провайдер
выбирается переменной ``LLM_PROVIDER``, без выпуска; второй, если у него есть ключ,
подхватывает ход при отказе первого (:class:`app.llm.failover.FailoverLLMClient`).

Здесь — только данные о провайдерах: панель CRM, тревога владельцу и сборка клиента берут
отсюда название, имя переменной с ключом и адрес пополнения счёта, чтобы тексты не
говорили «пополните Gemini», когда отвечает Mercury.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

__all__ = ["PROVIDERS", "ProviderInfo", "active", "api_key", "fallback"]


@dataclass(frozen=True, slots=True)
class ProviderInfo:
    """Провайдер модели глазами владельца."""

    key: str
    #: Как его называть в CRM и тревогах.
    title: str
    #: Переменная сервера с ключом.
    env_key: str
    #: Где пополнить счёт — дословно, как путь в кабинете.
    billing: str


PROVIDERS: Final[dict[str, ProviderInfo]] = {
    "gemini": ProviderInfo("gemini", "Gemini", "GEMINI_API_KEY", "ai.studio → Projects → Billing"),
    "inception": ProviderInfo(
        "inception", "Mercury (Inception)", "INCEPTION_API_KEY", "platform.inceptionlabs.ai → Billing"
    ),
}


def api_key(settings: Any, provider: str) -> str:
    """Ключ провайдера из настроек; пустая строка — ключа нет."""
    field = {"gemini": "gemini_api_key", "inception": "inception_api_key"}.get(provider, "")
    return str(getattr(settings, field, "") or "").strip()


def active(settings: Any) -> ProviderInfo:
    """Основной провайдер. Неизвестное значение — Gemini, как было до выбора."""
    return PROVIDERS.get(str(getattr(settings, "llm_provider", "gemini") or "gemini"), PROVIDERS["gemini"])


def fallback(settings: Any) -> ProviderInfo | None:
    """Запасной провайдер с ключом или ``None``: ``auto`` — второй из двух, ``none`` — никто."""
    primary = active(settings).key
    choice = str(getattr(settings, "llm_fallback_provider", "auto") or "auto")
    if choice == "none":
        return None
    if choice == "auto":
        candidates = [key for key in PROVIDERS if key != primary]
    else:
        candidates = [choice] if choice != primary else []
    for key in candidates:
        if api_key(settings, key):
            return PROVIDERS[key]
    return None
