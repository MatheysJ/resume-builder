"""What every assisted application shares: reading the fields of one step from its
HTML, and the loop that fills a step, waits for you where needed, moves on and
stops at the send button. Each site (linkedin.py, gupy.py) gives its buttons and
its reasons to stop.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup, NavigableString, Tag

from jobhunt.answers import Field, Resolution
from jobhunt.text import normalize

MAX_STEPS = 12
_PLACEHOLDERS = {"selecione uma opcao", "select an option", "selecione", "select", ""}
_REQUIRED_WORD = re.compile(r"\s*(\*|\bobrigat[óo]rio\b|\brequired\b)\s*$", re.IGNORECASE)
_NUMBERING = re.compile(r"^\s*\d+\s*[.)-]\s*")
# Text next to a field that is not its question: limits, counters, placeholders.
_HELPER = re.compile(r"^(max|maximo|[\d ]+(caracteres|characters)|type your answer|write here|"
                     r"digite|escreva aqui|opcional|optional)\b")
_CONTROLS = ("input", "select", "textarea", "button")
_REJECT_COOKIES = re.compile(r"^(rejeitar todos|reject all|recusar todos|recusar)$", re.IGNORECASE)


# --- the form, from HTML ------------------------------------------------------------

def _text(tag: Tag | None) -> str:
    if tag is None:
        return ""
    # Some sites repeat labels for screen readers inside the same element.
    hidden = tag.select(".visually-hidden")
    pieces = [t.get_text(" ", strip=True) for t in hidden] if hidden else []
    text = " ".join(pieces) if pieces else tag.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


def _preceding_text(element: Tag) -> str:
    """The question written just before a field (Gupy puts it in a paragraph, not in a
    label): the nearest text before it, skipping blocks that hold other fields and
    helper text such as "Máx. 1000 caracteres"."""
    node: Tag | None = element
    for _ in range(6):
        if node is None or node.name in ("form", "body", "[document]"):
            break
        for sibling in node.previous_siblings:
            if isinstance(sibling, NavigableString):
                text = str(sibling).strip()
            elif isinstance(sibling, Tag) and not sibling.find(_CONTROLS):
                text = _text(sibling)
            else:
                continue
            if text and not _HELPER.search(normalize(text)):
                return text
        node = node.parent
    return ""


def _label(soup: BeautifulSoup, element: Tag) -> str:
    element_id = element.get("id")
    if element_id:
        label = soup.find("label", attrs={"for": element_id})
        if label is not None and _text(label):
            return _text(label)
    wrapping = element.find_parent("label")
    if wrapping is not None and _text(wrapping):
        return _text(wrapping)
    for labelledby in str(element.get("aria-labelledby", "")).split():
        target = soup.find(id=labelledby)
        if target is not None and _text(target):
            return _text(target)
    if element.get("aria-label"):
        return str(element["aria-label"]).strip()
    fieldset = element.find_parent("fieldset")
    if fieldset is not None:
        legend = fieldset.find("legend")
        if legend is not None:
            return _text(legend)
    return _preceding_text(element) or str(element.get("placeholder", "")).strip()


def _required(label: str, element: Tag) -> bool:
    return (element.has_attr("required") or element.get("aria-required") == "true"
            or bool(_REQUIRED_WORD.search(label.rstrip(" :"))))


def _clean(label: str) -> str:
    """The question without numbering ("5."), a final ":" or the "*" and "Obrigatório"
    that screen readers get."""
    label = _NUMBERING.sub("", label)
    previous = None
    while previous != label:
        previous = label
        label = _REQUIRED_WORD.sub("", label.rstrip(" :")).strip()
    return label


def _selector(element: Tag) -> str:
    """How the browser finds the element: by id, else by name."""
    if element.get("id"):
        return f'[id="{element["id"]}"]'
    if element.get("name"):
        return f'{element.name}[name="{element["name"]}"]'
    return ""


def _max_length(element: Tag) -> int | None:
    value = str(element.get("maxlength", "")).strip()
    return int(value) if value.isdigit() else None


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
        key = _selector(element)
        if element.name == "select":
            options = [o for o in element.find_all("option")
                       if normalize(o.get_text()) not in _PLACEHOLDERS]
            chosen = element.find("option", selected=True)
            current = chosen.get_text(strip=True) if chosen and chosen in options else ""
            fields.append(Field(_clean(label), "select",
                                tuple(o.get_text(strip=True) for o in options), required,
                                key, current=current))
        elif element.name == "textarea":
            fields.append(Field(_clean(label), "textarea", (), required, key,
                                current=element.get_text(strip=True),
                                max_length=_max_length(element)))
        elif kind_attr == "radio":
            name = str(element.get("name", ""))
            fieldset = element.find_parent("fieldset")
            legend = fieldset.find("legend") if fieldset else None
            group_label = _text(legend) if legend else label
            option_label = soup.find("label", attrs={"for": element.get("id")}) if element.get(
                "id") else None
            option = _text(option_label) or str(element.get("value", ""))
            target = (f'label[for="{element["id"]}"]' if option_label is not None
                      else f'input[name="{name}"][value="{element.get("value", "")}"]')
            current = option if element.has_attr("checked") else ""
            if name in radios:
                old = fields[radios[name]]
                fields[radios[name]] = Field(
                    old.label, "radio", old.options + (option,), old.required or required,
                    old.key, old.option_keys + (target,), old.current or current)
            else:
                radios[name] = len(fields)
                fields.append(Field(_clean(group_label), "radio", (option,),
                                    required or _required(group_label, element),
                                    f'input[name="{name}"]', (target,), current))
        elif kind_attr == "checkbox":
            fields.append(Field(_clean(label), "checkbox", (), required, key,
                                current="sim" if element.has_attr("checked") else ""))
        elif kind_attr == "file":
            fields.append(Field(_clean(label) or "Currículo", "file", (), required, key))
        else:
            kind = "number" if kind_attr == "number" else "text"
            fields.append(Field(_clean(label), kind, (), required, key,
                                current=str(element.get("value", "")).strip(),
                                max_length=_max_length(element)))
    return fields


def learned(before: list[Field], html_after: str) -> list[tuple[Field, str]]:
    """What you typed in the fields left to you: each of `before` that now has a value.
    Matched by selector, so a field of another page never counts."""
    after = {item.key: item for item in parse_fields(html_after) if item.key}
    found = []
    for item in before:
        now = after.get(item.key)
        if (now is not None and now.current and item.kind not in ("file", "checkbox")
                and item.label):
            found.append((item, now.current))
    return found


# --- the browser ----------------------------------------------------------------------

@dataclass
class Outcome:
    status: str  # filled (stopped before sending), submitted, external, stopped, failed
    answers: list[dict] = field(default_factory=list)  # label, value, origin, note
    screenshot: str | None = None
    message: str = ""


@dataclass(frozen=True)
class Buttons:
    next: re.Pattern[str]
    submit: re.Pattern[str]


def fill(container: Any, item: Field, value: str) -> None:
    if item.kind == "file":
        container.locator(item.key).set_input_files(value)
    elif item.kind == "select":
        container.locator(item.key).select_option(label=value)
    elif item.kind == "radio":
        container.locator(item.option_keys[item.options.index(value)]).first.click()
    elif item.kind == "checkbox":
        if normalize(value) in ("sim", "yes", "true"):
            container.locator(item.key).check()
    else:
        container.locator(item.key).fill(value)


def reject_cookies(page: Any) -> None:
    """The cookie banner, answered with the least: reject the optional ones."""
    button = page.get_by_role("button", name=_REJECT_COOKIES)
    try:
        if button.count():
            button.first.click(timeout=3000)
    except Exception:  # the banner went away or is not clickable: nothing to do
        pass


def _snapshot(container: Any) -> str:
    try:
        return container.inner_html()
    except Exception:  # the page is changing
        return ""


def wait_for_change(page: Any, container: Any, url: str, html: str, seconds: float = 10) -> None:
    """After a click on "next": until the address or the form changes (a new page or a
    new step in the same dialog), and the page has loaded."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        page.wait_for_timeout(300)
        if page.url != url or _snapshot(container) not in ("", html):
            break
    try:
        page.wait_for_load_state("domcontentloaded", timeout=10000)
    except Exception:
        pass


def run_steps(
    page: Any,
    container: Any,
    resolve_field: Callable[[Field], Resolution],
    *,
    buttons: Buttons,
    screenshot_path: Path,
    wait: Callable[[str], str],
    log: Callable[[str], None],
    blocked: Callable[[str], str | None] = lambda text: None,
    learn: Callable[[Field, str], None] = lambda item, value: None,
    debug_dir: Path | None = None,
) -> Outcome:
    """Fill step after step until the send button, which is never clicked. `blocked`
    reads the text of a step and says why it must be left to you (a test, a video);
    `learn` gets what you typed where the answers had nothing."""
    outcome = Outcome("failed")
    for step in range(1, MAX_STEPS + 1):
        page.wait_for_timeout(800)
        reject_cookies(page)
        if debug_dir is not None:
            debug_dir.mkdir(parents=True, exist_ok=True)
            (debug_dir / f"etapa-{step:02}.html").write_text(_snapshot(container),
                                                             encoding="utf-8")
            page.screenshot(path=str(debug_dir / f"etapa-{step:02}.png"), full_page=True)
        reason = blocked(container.inner_text())
        if reason:
            outcome.status, outcome.message = "stopped", reason
            wait(f"{reason}; termine na janela e pressione Enter aqui ")
            return outcome
        missing: list[str] = []
        left: list[Field] = []
        for item in parse_fields(container.inner_html()):
            if item.current and item.kind != "file":
                outcome.answers.append({"label": item.label, "value": item.current,
                                        "origin": "site", "note": "já preenchido"})
                continue
            found = resolve_field(item)
            outcome.answers.append({"label": item.label, "value": found.value,
                                    "origin": found.origin, "note": found.note})
            if found.value is None:
                left.append(item)
                if item.required:
                    missing.append(f"{item.label} ({found.note})")
                continue
            try:
                fill(container, item, found.value)
            except Exception as error:  # the page changed under us: leave it to you
                left.append(item)
                missing.append(f"{item.label} (não consegui preencher: {error})")
        if missing:
            log(f"etapa {step}: preencha na janela, sem avançar:\n  " + "\n  ".join(missing))
            url = page.url
            wait("depois de preencher, pressione Enter aqui ")
            if page.url == url:
                for item, value in learned(left, _snapshot(container)):
                    learn(item, value)
                    log(f"  resposta guardada: {item.label} → {value}")
        submit = container.get_by_role("button", name=buttons.submit)
        if submit.count():
            screenshot_path.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(screenshot_path), full_page=False)
            outcome.screenshot = screenshot_path.as_posix()
            log("o formulário está pronto e parou antes do envio; revise na janela")
            reply = wait("depois de enviar (ou desistir), digite s se enviou e pressione Enter ")
            outcome.status = "submitted" if normalize(reply) in ("s", "sim") else "filled"
            return outcome
        following = container.get_by_role("button", name=buttons.next)
        if not following.count():
            wait("não achei o botão para avançar; avance na janela e pressione Enter ")
            continue
        url, html = page.url, _snapshot(container)
        following.first.click()
        wait_for_change(page, container, url, html)
    outcome.message = f"o formulário passou de {MAX_STEPS} etapas; termine na janela"
    wait("pressione Enter para fechar ")
    return outcome


def open_browser(playwright: Any, user_data_dir: Path) -> Any:
    """The installed Google Chrome with its own profile in data/browser/: logins stay
    there between runs, and no browser is downloaded. The sandbox stays on (without it
    Chrome shows a warning) and the interface is in Portuguese."""
    return playwright.chromium.launch_persistent_context(
        str(user_data_dir), channel="chrome", headless=False, chromium_sandbox=True,
        locale="pt-BR", viewport={"width": 1280, "height": 900},
    )


def login(start_url: str, user_data_dir: Path, *, wait: Callable[[str], str] = input) -> None:
    """Open the site so you log in by hand; the session stays in data/browser/."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        context = open_browser(playwright, user_data_dir)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(start_url, wait_until="domcontentloaded")
            reject_cookies(page)
            wait("faça login na janela do Chrome e pressione Enter aqui quando terminar ")
        finally:
            context.close()
