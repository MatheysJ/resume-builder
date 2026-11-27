"""LinkedIn Easy Apply ("Candidatura simplificada"), assisted.

`parse_fields` reads the form of one step from its HTML and is tested against
saved HTML. `apply` drives Chrome with Playwright: you log in by hand once (the
session lives in data/browser/, no password is stored), it fills what the
answers know, waits for you on what they don't, and stops at the send button
with a screenshot. You review and click "Enviar". LinkedIn's terms forbid
automation: keep it to a few applications a day, with a person at the screen.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from bs4 import BeautifulSoup, Tag

from jobhunt.answers import Field, Resolution
from jobhunt.text import normalize

MAX_STEPS = 12
_PLACEHOLDERS = {"selecione uma opcao", "select an option", "selecione", "select", ""}
_EASY_APPLY = re.compile(r"candidatura simplificada|easy apply", re.IGNORECASE)
_SUBMIT = re.compile(r"enviar candidatura|submit application", re.IGNORECASE)
_NEXT = re.compile(r"^(avançar|próximo|continuar|revisar|next|continue|review)", re.IGNORECASE)
_LOGIN = re.compile(r"/(login|authwall|checkpoint|uas/login)")


# --- the form, from HTML ------------------------------------------------------------

def _text(tag: Tag | None) -> str:
    if tag is None:
        return ""
    # LinkedIn repeats some labels for screen readers inside the same element.
    hidden = tag.select(".visually-hidden")
    pieces = [t.get_text(" ", strip=True) for t in hidden] if hidden else []
    text = " ".join(pieces) if pieces else tag.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


def _label(soup: BeautifulSoup, element: Tag) -> str:
    element_id = element.get("id")
    if element_id:
        label = soup.find("label", attrs={"for": element_id})
        if label is not None and _text(label):
            return _text(label)
    if element.get("aria-label"):
        return str(element["aria-label"]).strip()
    fieldset = element.find_parent("fieldset")
    if fieldset is not None:
        legend = fieldset.find("legend")
        if legend is not None:
            return _text(legend)
    return str(element.get("placeholder", "")).strip()


_REQUIRED_WORD = re.compile(r"\s*(\*|\bobrigat[óo]rio\b|\brequired\b)\s*$", re.IGNORECASE)


def _required(label: str, element: Tag) -> bool:
    return (element.has_attr("required") or element.get("aria-required") == "true"
            or bool(_REQUIRED_WORD.search(label)))


def _clean(label: str) -> str:
    """The question without the "*" or "Obrigatório" that screen readers get."""
    previous = None
    while previous != label:
        previous, label = label, _REQUIRED_WORD.sub("", label).strip()
    return label


def parse_fields(html: str) -> list[Field]:
    """Every field of one step of the form, in order. Radio buttons of one name are one
    field; a value the site already filled in goes to `current`."""
    soup = BeautifulSoup(html, "html.parser")
    fields: list[Field] = []
    radios: dict[str, int] = {}
    for element in soup.find_all(["input", "select", "textarea"]):
        kind_attr = str(element.get("type", "text")).lower()
        if element.name == "input" and kind_attr in ("hidden", "submit", "button", "search"):
            continue
        label = _label(soup, element)
        required = _required(label, element)
        if element.name == "select":
            options = [o for o in element.find_all("option")
                       if normalize(o.get_text()) not in _PLACEHOLDERS]
            chosen = element.find("option", selected=True)
            current = chosen.get_text(strip=True) if chosen and chosen in options else ""
            fields.append(Field(_clean(label), "select",
                                tuple(o.get_text(strip=True) for o in options), required,
                                str(element.get("id", "")), current=current))
        elif element.name == "textarea":
            fields.append(Field(_clean(label), "textarea", (), required,
                                str(element.get("id", "")), current=element.get_text(strip=True)))
        elif kind_attr == "radio":
            name = str(element.get("name", ""))
            fieldset = element.find_parent("fieldset")
            group_label = _text(fieldset.find("legend")) if fieldset and fieldset.find(
                "legend") else label
            option_label = soup.find("label", attrs={"for": element.get("id")})
            option = _text(option_label) or str(element.get("value", ""))
            current = option if element.has_attr("checked") else ""
            if name in radios:
                old = fields[radios[name]]
                fields[radios[name]] = Field(
                    old.label, "radio", old.options + (option,), old.required or required,
                    old.key, old.option_keys + (str(element.get("id", "")),),
                    old.current or current)
            else:
                radios[name] = len(fields)
                fields.append(Field(_clean(group_label), "radio", (option,),
                                    required or _required(group_label, element), name,
                                    (str(element.get("id", "")),), current))
        elif kind_attr == "checkbox":
            fields.append(Field(_clean(label), "checkbox", (), required,
                                str(element.get("id", "")),
                                current="sim" if element.has_attr("checked") else ""))
        elif kind_attr == "file":
            fields.append(Field(_clean(label) or "Currículo", "file", (), required,
                                str(element.get("id", ""))))
        else:
            kind = "number" if kind_attr == "number" else "text"
            fields.append(Field(_clean(label), kind, (), required,
                                str(element.get("id", "")),
                                current=str(element.get("value", "")).strip()))
    return fields


# --- the browser ----------------------------------------------------------------------

@dataclass
class Outcome:
    status: str  # filled (stopped before sending), submitted, external, failed
    answers: list[dict] = field(default_factory=list)  # label, value, origin, note
    screenshot: str | None = None
    message: str = ""


def _fill(dialog, item: Field, value: str) -> None:
    if item.kind == "file":
        dialog.locator(f'[id="{item.key}"]').set_input_files(value)
    elif item.kind == "select":
        dialog.locator(f'[id="{item.key}"]').select_option(label=value)
    elif item.kind == "radio":
        option_id = item.option_keys[item.options.index(value)]
        dialog.locator(f'label[for="{option_id}"]').click()
    elif item.kind == "checkbox":
        if normalize(value) in ("sim", "yes", "true"):
            dialog.locator(f'[id="{item.key}"]').check()
    else:
        dialog.locator(f'[id="{item.key}"]').fill(value)


def apply(
    job_url: str,
    resolve_field: Callable[[Field], Resolution],
    *,
    user_data_dir: Path,
    screenshot_path: Path,
    wait: Callable[[str], str] = input,
    log: Callable[[str], None] = print,
) -> Outcome:
    """Fill the Easy Apply form of one job and stop before sending."""
    from playwright.sync_api import sync_playwright

    outcome = Outcome("failed")
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            str(user_data_dir), channel="chrome", headless=False,
            viewport={"width": 1280, "height": 900},
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(job_url, wait_until="domcontentloaded")
            if _LOGIN.search(page.url):
                wait("faça login no LinkedIn na janela do Chrome e pressione Enter aqui ")
                page.goto(job_url, wait_until="domcontentloaded")
            button = page.get_by_role("button", name=_EASY_APPLY).first
            try:
                button.wait_for(timeout=15000)
            except Exception:
                outcome.status = "external"
                outcome.message = ("a vaga não tem candidatura simplificada; candidate-se pelo "
                                   f"site da empresa: {job_url}")
                return outcome
            button.click()
            dialog = page.get_by_role("dialog").first
            dialog.wait_for(timeout=15000)

            for step in range(1, MAX_STEPS + 1):
                page.wait_for_timeout(800)
                missing = []
                for item in parse_fields(dialog.inner_html()):
                    if item.current and item.kind != "file":
                        outcome.answers.append({"label": item.label, "value": item.current,
                                                "origin": "site", "note": "já preenchido"})
                        continue
                    found = resolve_field(item)
                    outcome.answers.append({"label": item.label, "value": found.value,
                                            "origin": found.origin, "note": found.note})
                    if found.value is None:
                        if item.required:
                            missing.append(f"{item.label} ({found.note})")
                        continue
                    try:
                        _fill(dialog, item, found.value)
                    except Exception as error:
                        missing.append(f"{item.label} (não consegui preencher: {error})")
                if missing:
                    log(f"etapa {step}: preencha na janela:\n  " + "\n  ".join(missing))
                    wait("depois de preencher, pressione Enter aqui ")
                submit = dialog.get_by_role("button", name=_SUBMIT)
                if submit.count():
                    screenshot_path.parent.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(screenshot_path), full_page=False)
                    outcome.screenshot = str(screenshot_path)
                    log("o formulário está pronto e parou antes do envio; revise na janela")
                    reply = wait("depois de enviar (ou desistir), digite s se enviou e "
                                 "pressione Enter ")
                    outcome.status = "submitted" if normalize(reply) in ("s", "sim") else "filled"
                    return outcome
                following = dialog.get_by_role("button", name=_NEXT)
                if not following.count():
                    wait("não achei o botão para avançar; avance na janela e pressione Enter ")
                    continue
                following.first.click()
            outcome.message = f"o formulário passou de {MAX_STEPS} etapas; termine na janela"
            wait("pressione Enter para fechar ")
            return outcome
        finally:
            context.close()
