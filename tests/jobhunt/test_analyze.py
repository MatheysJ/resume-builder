from dataclasses import replace

from jobhunt.analyze import (
    Analysis,
    analysis_key,
    batch_outcome,
    batch_request,
    candidate,
    from_json,
    job_text,
    to_json,
)
from jobhunt.db import Posting
from jobhunt.llm import Completion, LLMError, Usage
from jobhunt.master import Master
from jobhunt.profile import load_profile

POSTING = Posting("linkedin", "li-1", "https://x/1", "Dev Java", "Acme", "Remoto",
                  description="Buscamos pessoa desenvolvedora Java.")


def setup(data_dir, example):
    return load_profile(data_dir / "profile.yaml"), Master(data_dir / "master.yaml", example)


def test_job_text_has_title_place_link_and_description():
    assert job_text(POSTING) == (
        "Dev Java\nAcme · Remoto\nhttps://x/1\n\nBuscamos pessoa desenvolvedora Java."
    )


def test_compact_candidate_keeps_every_id_with_fewer_characters(data_dir, example):
    profile, master = setup(data_dir, example)
    long = replace(example.sections[0].entries[0], bullets=("x " * 200,))
    master = Master(master.path, replace(example, sections=(
        replace(example.sections[0], entries=(long,)), *example.sections[1:])))

    full, compact = candidate(profile, master), candidate(profile, master, compact=True)

    assert "s0.e0.b0" in compact and len(compact) < len(full)
    assert "…" in compact
    assert "- Java: 6 anos" in compact


def test_analysis_key_changes_with_what_the_analysis_depends_on(data_dir, example):
    profile, master = setup(data_dir, example)
    key = analysis_key(profile, master, "vaga")

    assert key == analysis_key(profile, master, "vaga")
    assert key != analysis_key(profile, master, "outra vaga")
    other_model = profile.model_copy(update={"models": profile.models.model_copy(update={
        "analyze": profile.models.analyze.model_copy(update={"model": "claude-sonnet-5-5"})})})
    assert key != analysis_key(other_model, master, "vaga")
    edited = Master(master.path, replace(example, summary="Outro resumo"))
    assert key != analysis_key(profile, edited, "vaga")  # editing the master invalidates it
    fewer = Master(master.path, replace(example, sections=example.sections[1:]))
    assert key != analysis_key(profile, fewer, "vaga")


def test_batch_request_and_outcome(data_dir, example, analysis_data):
    profile, master = setup(data_dir, example)
    request = batch_request("job-7", profile, master, "texto")

    assert (request.custom_id, request.model, request.effort) == (
        "job-7", "claude-haiku-5-5", "low")
    assert "texto" in request.messages[0]["content"]

    analysis = batch_outcome(Completion(analysis_data, "m", Usage(1, 1)), master)
    assert isinstance(analysis, Analysis) and analysis.company == "Fintech Exemplo"
    assert batch_outcome(LLMError("o pedido do lote terminou como expired"), master) == (
        "o pedido do lote terminou como expired"
    )
    assert "não segue o schema" in batch_outcome(
        Completion({"role": 1}, "m", Usage(1, 1)), master)


def test_json_round_trip(analysis_data):
    analysis = Analysis.model_validate(analysis_data)

    assert from_json(to_json(analysis)) == analysis
