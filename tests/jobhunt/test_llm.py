import os
from contextlib import closing
from types import SimpleNamespace

import anthropic
import pytest

from jobhunt import db, llm
from jobhunt.profile import StepModel

USAGE = llm.Usage(input_tokens=1_000_000, output_tokens=100_000, cache_read_tokens=2_000_000,
                  cache_write_tokens=400_000)


def test_cost_adds_every_kind_of_token():
    # Sonnet 5.5: 2 + 0.1 × 10 + 2 × 0.10 + 0.4 × 2.50
    assert llm.cost_usd("claude-sonnet-5-5", USAGE) == pytest.approx(2 + 1 + 0.2 + 1)
    assert llm.cost_usd("modelo-desconhecido", USAGE) is None


def test_complete_step_records_usage_and_stops_at_the_budget(tmp_path, fake_model):
    model = fake_model([{"ok": 1}, {"ok": 2}], usage=USAGE)
    step = StepModel(model="claude-sonnet-5-5")
    with closing(db.connect(tmp_path / "jobs.db")) as connection:
        result = llm.complete_step(
            model, connection, step="tailor", config=step, budget_usd=4.0,
            system=[], messages=[], schema={},
        )
        assert result.data == {"ok": 1}
        assert db.spent_today(connection) == pytest.approx(4.2)

        with pytest.raises(llm.BudgetError, match="orçamento diário esgotado"):
            llm.complete_step(
                model, connection, step="tailor", config=step, budget_usd=4.0,
                system=[], messages=[], schema={},
            )
        rows = connection.execute("SELECT * FROM model_usage").fetchall()

    assert len(rows) == 1 and len(model.calls) == 1
    assert (rows[0]["cache_read_tokens"], rows[0]["cache_write_tokens"]) == (2_000_000, 400_000)


def test_load_env_reads_only_anthropic_keys_and_keeps_the_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "ja-definido")
    monkeypatch.delenv("OTHER_SECRET", raising=False)
    env = tmp_path / ".env"
    env.write_text(
        '# comentário\nexport ANTHROPIC_API_KEY="sk-teste"\nANTHROPIC_BASE_URL=outro\n'
        "OTHER_SECRET=x\n",
        encoding="utf-8",
    )

    llm.load_env(tmp_path / "nao-existe", env)

    assert os.environ["ANTHROPIC_API_KEY"] == "sk-teste"
    assert os.environ["ANTHROPIC_BASE_URL"] == "ja-definido"
    assert "OTHER_SECRET" not in os.environ


def test_missing_key_is_a_clear_error(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    with pytest.raises(llm.LLMError, match="defina ANTHROPIC_API_KEY"):
        llm.AnthropicModel()


class FakeMessages:
    def __init__(self, response):
        self.response = response
        self.requests = []

    def create(self, **request):
        self.requests.append(request)
        return self.response


def response(text='{"a": 1}', stop_reason="end_turn", model="claude-haiku-5-5"):
    return SimpleNamespace(
        stop_reason=stop_reason,
        model=model,
        content=[SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text=text)],
        usage=SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=None,
                              cache_creation_input_tokens=3),
    )


def sdk_model(answer) -> tuple[llm.AnthropicModel, FakeMessages, FakeMessages]:
    plain, beta = FakeMessages(answer), FakeMessages(answer)
    model = object.__new__(llm.AnthropicModel)
    model._anthropic = anthropic
    model._client = SimpleNamespace(messages=plain, beta=SimpleNamespace(messages=beta))
    return model, plain, beta


def call(model, name="claude-haiku-5-5", effort="low"):
    return model.complete(
        model=name, effort=effort, system=[llm.SystemBlock("a"), llm.SystemBlock("b", cache=True)],
        messages=[{"role": "user", "content": "oi"}], schema={"type": "object"}, max_tokens=100,
    )


def test_request_uses_structured_output_effort_and_cache():
    model, plain, beta = sdk_model(response())

    result = call(model)

    (request,) = plain.requests
    assert not beta.requests
    assert request["output_config"] == {
        "format": {"type": "json_schema", "schema": {"type": "object"}}, "effort": "low",
    }
    assert request["system"] == [
        {"type": "text", "text": "a"},
        {"type": "text", "text": "b", "cache_control": {"type": "ephemeral"}},
    ]
    assert result.data == {"a": 1}
    assert result.usage == llm.Usage(10, 5, cache_read_tokens=0, cache_write_tokens=3)


def test_sonnet_and_opus_get_the_server_side_fallback():
    model, plain, beta = sdk_model(response(model="claude-sonnet-5-5"))

    call(model, "claude-sonnet-5-5", effort=None)

    (request,) = beta.requests
    assert not plain.requests
    assert request["betas"] == [llm.FALLBACK_BETA]
    assert request["fallbacks"] == "default"
    assert "effort" not in request["output_config"]


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (response(stop_reason="refusal"), "recusou"),
        (response(stop_reason="max_tokens"), "foi cortada"),
        (response(text="não é json"), "JSON válido"),
    ],
)
def test_bad_answers_are_errors(answer, message):
    model, _, _ = sdk_model(answer)

    with pytest.raises(llm.LLMError, match=message):
        call(model)
