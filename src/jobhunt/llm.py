"""Claude API at the border: one structured-output call, its usage and the daily budget.

Everything else talks to a `LanguageModel`, so tests pass a fake one and never
touch the network. `AnthropicModel` is the only code that imports the SDK.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from jobhunt import db
from jobhunt.profile import StepModel

API_KEY = "ANTHROPIC_API_KEY"

# US$ per million tokens: input, output, cache read, cache write (5-minute TTL).
# Prices of nov/2026 (platform.claude.com/docs/en/about-claude/pricing). The
# fallback models are here because a declined request may be served by one.
PRICES: dict[str, tuple[float, float, float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-sonnet-5": (2.00, 10.00, 0.20, 2.50),
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "claude-opus-5": (5.00, 25.00, 0.50, 6.25),
    "claude-opus-4-8": (5.00, 25.00, 0.50, 6.25),
}

# Models whose safety classifiers may decline a request; the API then reruns it
# on a fallback model inside the same call (server-side fallback, beta).
FALLBACK_MODELS = frozenset({"claude-sonnet-5-5", "claude-opus-5-5"})
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLMError(RuntimeError):
    pass


class BudgetError(LLMError):
    pass


@dataclass(frozen=True)
class SystemBlock:
    text: str
    cache: bool = False  # cache the prompt up to and including this block


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass(frozen=True)
class Completion:
    data: Any  # the JSON the model returned, already parsed
    model: str  # the model that answered, which may be a fallback
    usage: Usage


class LanguageModel(Protocol):
    def complete(
        self,
        *,
        model: str,
        effort: str | None,
        system: Sequence[SystemBlock],
        messages: Sequence[dict[str, Any]],
        schema: dict[str, Any],
        max_tokens: int,
    ) -> Completion: ...


def cost_usd(model: str, usage: Usage) -> float | None:
    price = PRICES.get(model)
    if price is None:
        return None
    input_price, output_price, read_price, write_price = price
    total = (
        usage.input_tokens * input_price
        + usage.output_tokens * output_price
        + usage.cache_read_tokens * read_price
        + usage.cache_write_tokens * write_price
    )
    return total / 1_000_000


def complete_step(
    llm: LanguageModel,
    connection: sqlite3.Connection,
    *,
    step: str,
    config: StepModel,
    budget_usd: float | None,
    system: Sequence[SystemBlock],
    messages: Sequence[dict[str, Any]],
    schema: dict[str, Any],
    max_tokens: int = 16000,
) -> Completion:
    """Check the daily budget, call the model and record what the call cost."""
    if budget_usd is not None:
        spent = db.spent_today(connection)
        if spent >= budget_usd:
            raise BudgetError(
                f"orçamento diário esgotado: US$ {spent:.4f} de US$ {budget_usd:.2f} "
                "(models.daily_budget_usd no perfil)"
            )
    completion = llm.complete(
        model=config.model,
        effort=config.effort,
        system=system,
        messages=messages,
        schema=schema,
        max_tokens=max_tokens,
    )
    usage = completion.usage
    db.record_usage(
        connection,
        step=step,
        model=completion.model,
        input_tokens=usage.input_tokens,
        cache_read_tokens=usage.cache_read_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        output_tokens=usage.output_tokens,
        cost_usd=cost_usd(completion.model, usage),
    )
    return completion


def load_env(*paths: Path) -> None:
    """Read `ANTHROPIC_*` variables from `.env` files without overriding the environment."""
    for path in paths:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.removeprefix("export ").split("=", 1)
            key, value = key.strip(), value.strip().strip("\"'")
            if key.startswith("ANTHROPIC_") and value:
                os.environ.setdefault(key, value)


class AnthropicModel:
    def __init__(self) -> None:
        if not os.environ.get(API_KEY):
            raise LLMError(f"defina {API_KEY} no ambiente ou num arquivo .env")
        import anthropic

        self._anthropic = anthropic
        self._client = anthropic.Anthropic()

    def complete(
        self,
        *,
        model: str,
        effort: str | None,
        system: Sequence[SystemBlock],
        messages: Sequence[dict[str, Any]],
        schema: dict[str, Any],
        max_tokens: int,
    ) -> Completion:
        output_config: dict[str, Any] = {"format": {"type": "json_schema", "schema": schema}}
        if effort:
            output_config["effort"] = effort
        request: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": [_system_block(block) for block in system],
            "messages": list(messages),
            "output_config": output_config,
        }
        try:
            if model in FALLBACK_MODELS:
                response = self._client.beta.messages.create(
                    **request, betas=[FALLBACK_BETA], fallbacks="default"
                )
            else:
                response = self._client.messages.create(**request)
        except self._anthropic.AuthenticationError as error:
            raise LLMError(f"chave da API recusada ({API_KEY})") from error
        except self._anthropic.RateLimitError as error:
            raise LLMError("limite de requisições da API atingido; tente mais tarde") from error
        except self._anthropic.APIStatusError as error:
            raise LLMError(f"a API respondeu {error.status_code}: {error.message}") from error
        except self._anthropic.APIConnectionError as error:
            raise LLMError("sem conexão com a API da Anthropic") from error

        if response.stop_reason == "refusal":
            raise LLMError(f"o modelo {response.model} recusou o pedido")
        if response.stop_reason == "max_tokens":
            raise LLMError(f"a resposta passou de {max_tokens} tokens e foi cortada")
        texts = [block.text for block in response.content if block.type == "text"]
        if not texts:
            raise LLMError("a resposta do modelo veio sem texto")
        try:
            data = json.loads(texts[-1])
        except json.JSONDecodeError as error:
            raise LLMError("a resposta do modelo não é um JSON válido") from error

        usage = response.usage
        return Completion(
            data=data,
            model=response.model,
            usage=Usage(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_tokens=usage.cache_read_input_tokens or 0,
                cache_write_tokens=usage.cache_creation_input_tokens or 0,
            ),
        )


def _system_block(block: SystemBlock) -> dict[str, Any]:
    result: dict[str, Any] = {"type": "text", "text": block.text}
    if block.cache:
        result["cache_control"] = {"type": "ephemeral"}
    return result
