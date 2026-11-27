import io

import pytest
from pypdf import PdfReader

try:
    import weasyprint  # noqa: F401
except (ImportError, OSError):  # missing Pango raises OSError
    pytest.skip("WeasyPrint indisponível neste ambiente", allow_module_level=True)

from jobhunt import cli
from jobhunt.cli import EXIT_OK, main


def test_tailor_builds_a_real_one_page_pdf(data_dir, tmp_path, monkeypatch, fake_model,
                                           analysis_data, plan_data):
    job = tmp_path / "vaga.txt"
    job.write_text("Vaga de back-end com experiência em Java para o time.", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "make_model", lambda: fake_model([analysis_data, plan_data]))

    # --force: the example analysis scores 50, below the gate; this test is about the PDF.
    args = ["--data", str(data_dir), "tailor", "--text", str(job), "--name", "x", "--force"]
    assert main(args) == EXIT_OK

    reader = PdfReader(io.BytesIO((data_dir / "out" / "x.pdf").read_bytes()))
    assert len(reader.pages) == 1
    assert reader.metadata.subject == plan_data["headline"]
    assert "35 min" in reader.pages[0].extract_text()
