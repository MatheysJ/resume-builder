from pathlib import Path

from jobhunt.answers import Field
from jobhunt.apply.forms import parse_fields

# Synthetic: it follows the markup of LinkedIn's Easy Apply steps (labels repeated for
# screen readers, radio groups in fieldset/legend, values the site prefills) but was
# written for the test, not saved from a logged-in page.
HTML = (Path(__file__).parent / "fixtures" / "linkedin_easy_apply_step.html").read_text(
    encoding="utf-8")


def test_every_field_of_a_step_in_order():
    fields = parse_fields(HTML)

    assert [(f.label, f.kind) for f in fields] == [
        ("Endereço de e-mail", "select"),
        ("Número de celular", "text"),
        ("Carregar currículo", "file"),
        ("Quantos anos de experiência você tem com Java?", "text"),
        ("Qual o seu nível de inglês?", "select"),
        ("Você já trabalhou na Exemplo S.A.?", "radio"),
        ("Por que você quer trabalhar conosco?", "textarea"),
        ("Seguir Exemplo S.A. para receber atualizações", "checkbox"),
    ]


def test_details_of_each_field():
    email, phone, upload, years, english, worked, cover, follow = parse_fields(HTML)

    assert email == Field("Endereço de e-mail", "select", ("pessoa@example.com",), True,
                          '[id="email-select"]', current="pessoa@example.com")
    assert (phone.required, phone.key, phone.current) == (True, '[id="phone-input"]', "")
    assert (upload.kind, upload.key, upload.required) == ("file", '[id="resume-upload"]', False)
    assert english.options == ("Básico", "Intermediário", "Avançado", "Fluente")
    assert english.current == ""
    assert worked.options == ("Sim", "Não") and worked.key == 'input[name="worked"]'
    assert worked.option_keys == ('label[for="worked-yes"]', 'label[for="worked-no"]')
    assert worked.required
    assert (cover.required, follow.current) == (False, "sim")


def test_labels_fall_back_to_aria_and_placeholder():
    html = ('<input id="a" type="text" aria-label="Pretensão salarial">'
            '<input id="b" type="number" placeholder="Anos">')

    assert [(f.label, f.kind) for f in parse_fields(html)] == [
        ("Pretensão salarial", "text"), ("Anos", "number")]


def test_fields_without_id_are_found_by_name_and_keep_their_limit():
    html = ('<label>Fale sobre você <textarea name="about" maxlength="1500"></textarea></label>'
            '<fieldset><legend>Possui CNH?</legend>'
            '<input type="radio" name="cnh" value="sim"> <input type="radio" name="cnh" '
            'value="nao"></fieldset>')
    about, cnh = parse_fields(html)

    assert (about.label, about.key, about.max_length) == (
        "Fale sobre você", 'textarea[name="about"]', 1500)
    assert cnh.options == ("sim", "nao")
    assert cnh.option_keys == ('input[name="cnh"][value="sim"]', 'input[name="cnh"][value="nao"]')


# Synthetic too: it follows what a real Gupy application showed (questions in a paragraph
# above the field, numbered, "*" for required, a "Máx." note below, the "Introduce
# yourself" step); the answers are made up.
GUPY = (Path(__file__).parent / "fixtures" / "gupy_application_step.html").read_text(
    encoding="utf-8")


def test_questions_written_above_the_field_are_the_labels():
    tools, salary, benefits, about = parse_fields(GUPY)

    assert tools.label == "Quais tecnologias você usa no dia a dia?"
    assert (tools.key, tools.max_length, tools.required) == ('textarea[name="q4"]', 1000, False)
    assert (salary.label, salary.required, salary.current) == (
        "Informe seu salário bruto atual ou último", True, "7000")
    assert benefits.label == "Informe seu pacote de benefícios atual ou último"
    assert about.label.startswith("Tell us about yourself and your professional journey")
    assert about.max_length == 1500


def test_what_you_typed_is_learned_from_the_same_page():
    from jobhunt.apply.forms import learned

    before = [f for f in parse_fields(GUPY) if not f.current]
    after = GUPY.replace('placeholder="Type your answer here" required></textarea>',
                         'placeholder="Type your answer here" required>VR e plano de saúde'
                         '</textarea>')

    assert [(f.label, v) for f, v in learned(before, after)] == [
        ("Informe seu pacote de benefícios atual ou último", "VR e plano de saúde")]
    assert learned(before, "<main></main>") == []  # another page: nothing to learn


def test_buttons_of_each_site():
    from jobhunt.apply import gupy, linkedin

    assert gupy.BUTTONS.next.search("Save and continue")
    assert gupy.BUTTONS.next.search("Salvar e continuar")
    assert gupy.BUTTONS.submit.search("Finalizar candidatura")
    assert not gupy.BUTTONS.next.search("Finalizar candidatura")
    assert linkedin.BUTTONS.next.search("Avançar para a próxima etapa")
    assert linkedin.BUTTONS.submit.search("Enviar candidatura")
