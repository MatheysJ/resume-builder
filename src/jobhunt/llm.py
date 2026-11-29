"""Claude API at the border: one structured-output call, its usage and the daily budget.

Everything else talks to a `LanguageModel`, so tests pass a fake one and never
touch the network. `AnthropicModel` is the only code that imports the SDK.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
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
BATCH_DISCOUNT = 0.5  # the Batch API bills every token at half price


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


@dataclass(frozen=True)
class Request:
    """One call for a batch: the arguments of `LanguageModel.complete` plus an id."""

    custom_id: str
    model: str
    effort: str | None
    system: Sequence[SystemBlock]
    messages: Sequence[dict[str, Any]]
    schema: dict[str, Any]
    max_tokens: int = 16000


class BatchModel(Protocol):
    """The Batch API: half the price, answers within minutes to hours."""

    def submit(self, requests: Sequence[Request]) -> str: ...

    def ended(self, batch_id: str) -> bool: ...

    def results(self, batch_id: str) -> dict[str, Completion | LLMError]: ...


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


def cost_usd(model: str, usage: Usage, *, batch: bool = False) -> float | None:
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
    return total / 1_000_000 * (BATCH_DISCOUNT if batch else 1)


def check_budget(connection: sqlite3.Connection, budget_usd: float | None) -> None:
    if budget_usd is None:
        return
    spent = db.spent_today(connection)
    if spent >= budget_usd:
        raise BudgetError(
            f"orçamento diário esgotado: US$ {spent:.4f} de US$ {budget_usd:.2f} "
            "(models.daily_budget_usd no perfil; o dia conta em UTC)"
        )


def record(
    connection: sqlite3.Connection, step: str, completion: Completion, *, batch: bool = False
) -> None:
    usage = completion.usage
    db.record_usage(
        connection,
        step=step,
        model=completion.model,
        input_tokens=usage.input_tokens,
        cache_read_tokens=usage.cache_read_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        output_tokens=usage.output_tokens,
        cost_usd=cost_usd(completion.model, usage, batch=batch),
    )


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
    check_budget(connection, budget_usd)
    completion = llm.complete(
        model=config.model,
        effort=config.effort,
        system=system,
        messages=messages,
        schema=schema,
        max_tokens=max_tokens,
    )
    record(connection, step, completion)
    return completion


ENV_PREFIXES = ("ANTHROPIC_", "JOBHUNT_")


def load_env(*paths: Path) -> None:
    """Read `ANTHROPIC_*` and `JOBHUNT_*` variables from `.env` files, without overriding
    the environment. Other variables in the file are left alone."""
    for path in paths:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.removeprefix("export ").split("=", 1)
            key, value = key.strip(), value.strip().strip("\"'")
            if key.startswith(ENV_PREFIXES) and value:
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
        request = _params(model, effort, system, messages, schema, max_tokens)
        with self._errors():
            if model in FALLBACK_MODELS:
                response = self._client.beta.messages.create(
                    **request, betas=[FALLBACK_BETA], fallbacks="default"
                )
            else:
                response = self._client.messages.create(**request)
        return _completion(response, max_tokens)

    def submit(self, requests: Sequence[Request]) -> str:
        # A batch request can't set `fallbacks`: a refusal comes back as an error.
        items = [
            {
                "custom_id": request.custom_id,
                "params": _params(request.model, request.effort, request.system,
                                  request.messages, request.schema, request.max_tokens),
            }
            for request in requests
        ]
        with self._errors():
            batch = self._client.messages.batches.create(requests=items)
        return batch.id

    def ended(self, batch_id: str) -> bool:
        with self._errors():
            return self._client.messages.batches.retrieve(batch_id).processing_status == "ended"

    def results(self, batch_id: str) -> dict[str, Completion | LLMError]:
        found: dict[str, Completion | LLMError] = {}
        with self._errors():
            for item in self._client.messages.batches.results(batch_id):
                result = item.result
                if result.type != "succeeded":
                    found[item.custom_id] = LLMError(
                        f"o pedido do lote terminou como {result.type}"
                    )
                    continue
                try:
                    found[item.custom_id] = _completion(result.message, 16000)
                except LLMError as error:
                    found[item.custom_id] = error
        return found

    @contextmanager
    def _errors(self) -> Iterator[None]:
        try:
            yield
        except self._anthropic.AuthenticationError as error:
            raise LLMError(f"chave da API recusada ({API_KEY})") from error
        except self._anthropic.RateLimitError as error:
            raise LLMError("limite de requisições da API atingido; tente mais tarde") from error
        except self._anthropic.APIStatusError as error:
            raise LLMError(f"a API respondeu {error.status_code}: {error.message}") from error
        except self._anthropic.APIConnectionError as error:
            raise LLMError("sem conexão com a API da Anthropic") from error


def _params(
    model: str,
    effort: str | None,
    system: Sequence[SystemBlock],
    messages: Sequence[dict[str, Any]],
    schema: dict[str, Any],
    max_tokens: int,
) -> dict[str, Any]:
    output_config: dict[str, Any] = {"format": {"type": "json_schema", "schema": schema}}
    if effort:
        output_config["effort"] = effort
    return {
        "model": model,
        "max_tokens": max_tokens,
        "system": [_system_block(block) for block in system],
        "messages": list(messages),
        "output_config": output_config,
    }


def _completion(response: Any, max_tokens: int) -> Completion:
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
