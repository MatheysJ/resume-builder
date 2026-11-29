import copy
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest

from jobhunt.llm import Completion, LLMError, Request, SystemBlock, Usage

EXAMPLE_RESUME = Path(__file__).resolve().parents[2] / "examples" / "resume.yaml"


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """A data folder with the profile template and the example resume as the master."""
    data = tmp_path / "data"
    data.mkdir()
    template = files("jobhunt").joinpath("templates", "profile.yaml")
    (data / "profile.yaml").write_text(template.read_text(encoding="utf-8"), encoding="utf-8")
    shutil.copy(EXAMPLE_RESUME, data / "master.yaml")
    return data


# A language model that answers from a script, so tests never touch the network.
ANALYSIS: dict[str, Any] = {
    "company": "Fintech Exemplo",
    "role": "Engenheira de Software Back-end",
    "seniority": "senior",
    "work_model": "remote",
    "contract": "CLT",
    "salary": {"min": 14000, "max": 18000, "currency": "BRL", "period": "month"},
    "benefits": ["plano de saúde"],
    "requirements": [
        {"text": "Java", "required": True, "core": True, "match": "yes", "evidence": "s0.e0.b1"},
        {"text": "Kafka", "required": False, "core": False, "match": "partial",
         "evidence": "s0.e1.b0"},
        {"text": "Go", "required": True, "core": False, "match": "no", "evidence": None},
    ],
    "warnings": [],
    "summary": "Back-end Java em fintech.",
}

PLAN: dict[str, Any] = {
    "headline": "Engenheira de Software Back-end · Java e AWS",
    "summary": "Back-end em Java com 6 anos em pagamentos.",
    "keep": [
        {"item": "s0.e0", "bullets": [1, 0]},
        {"item": "s0.e1", "bullets": []},
        {"item": "s3.e0", "bullets": []},
    ],
    "rewrite": [
        {"bullet": "s0.e0.b1", "text": "Conciliação de **4 h para 35 min** com lotes e filas SQS."},
    ],
    "skills": ["s2.k1", "s2.k0"],
    "pitch": "Sou engenheira de software com 6 anos em pagamentos. Reduzi a conciliação de "
             "4 h para 35 min com lotes paralelos e filas SQS.",
}


@dataclass
class FakeModel:
    """Returns the scripted answers in order and keeps every request it got."""

    answers: list[Any]
    model: str = "claude-sonnet-5-5"
    usage: Usage = Usage(input_tokens=1000, output_tokens=200, cache_read_tokens=500)
    calls: list[dict[str, Any]] = field(default_factory=list)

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
        self.calls.append({
            "model": model, "effort": effort, "system": list(system),
            "messages": list(messages), "schema": schema,
        })
        return Completion(data=self.answers.pop(0), model=model, usage=self.usage)

    # Batch API: a batch ends after `polls_to_end` calls to `ended`; an answer that
    # is an LLMError becomes a failed request.
    polls_to_end: int = 0
    batches: dict[str, dict[str, Any]] = field(default_factory=dict)

    def submit(self, requests: Sequence[Request]) -> str:
        batch_id = f"msgbatch_{len(self.batches) + 1}"
        self.batches[batch_id] = {"requests": list(requests), "polls": 0}
        return batch_id

    def ended(self, batch_id: str) -> bool:
        batch = self.batches[batch_id]
        batch["polls"] += 1
        return batch["polls"] > self.polls_to_end

    def results(self, batch_id: str) -> dict[str, Completion | LLMError]:
        found: dict[str, Completion | LLMError] = {}
        for request in self.batches[batch_id]["requests"]:
            answer = self.answers.pop(0)
            found[request.custom_id] = answer if isinstance(answer, LLMError) else Completion(
                data=answer, model=request.model, usage=self.usage)
        return found


@pytest.fixture
def analysis_data() -> dict[str, Any]:
    return copy.deepcopy(ANALYSIS)


@pytest.fixture
def plan_data() -> dict[str, Any]:
    return copy.deepcopy(PLAN)


@pytest.fixture
def fake_model() -> type[FakeModel]:
    return FakeModel
