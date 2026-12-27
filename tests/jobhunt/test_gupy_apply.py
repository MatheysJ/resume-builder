import pytest

from jobhunt.apply.gupy import blocked_reason


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("Etapa 3 de 4 · Teste de lógica · Você terá 30 minutos", "teste ou um vídeo"),
        ("Responda aos testes comportamentais abaixo", "teste ou um vídeo"),
        ("Grave um vídeo de até 2 minutos se apresentando", "teste ou um vídeo"),
        ("Você já se candidatou para esta vaga", "já se candidatou"),
        ("Perguntas da vaga · Qual a sua pretensão salarial?", None),
        ("Conte sobre testes automatizados que você escreveu", None),  # a question, not a test
    ],
)
def test_steps_left_to_you(text, reason):
    found = blocked_reason(text)

    assert (found is None) if reason is None else (reason in found)
