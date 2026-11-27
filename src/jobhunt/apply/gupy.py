"""Gupy application, assisted.

Gupy takes no PDF: the company reads your Gupy profile (kept complete by hand,
from the master resume), the questions of the job and a free-text field, which
gets the application text `jobhunt tailor` wrote. Chrome opens the job with the
session in data/browser/ (log in once with `jobhunt login gupy`, or when asked),
the shared loop in forms.py fills what the answers know and stops at the send
button.

Tests (logic, profile, English) and videos are never automated: the step stops
and they are yours. Answering them for you would be "providing false
information" in Gupy's terms (§5.7).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from jobhunt.answers import Field, Resolution
from jobhunt.apply.forms import Buttons, Outcome, open_browser, reject_cookies, run_steps
from jobhunt.text import normalize

LOGIN_URL = "https://portal.gupy.io"
APPLY = re.compile(r"candidatar-se|quero me candidatar|candidate-se|aplicar|apply", re.IGNORECASE)
# Gupy shows its interface in Portuguese or English, depending on the browser.
BUTTONS = Buttons(
    next=re.compile(r"salvar e continuar|save and continue|continuar|continue|próxim[oa]|"
                    r"avançar|seguir|next", re.IGNORECASE),
    submit=re.compile(r"finalizar candidatura|enviar candidatura|concluir candidatura|"
                      r"confirmar candidatura|submit application|finish application|"
                      r"send application", re.IGNORECASE),
)
LOGIN = re.compile(r"(login|signin|sign-in|entrar)", re.IGNORECASE)

# Matched against `normalize(text of the step)`.
_TEST = re.compile(
    r"\b(teste de (logica|perfil|ingles|personalidade|conhecimentos?|raciocinio)|"
    r"testes? (online|tecnicos?|comportamentais?)|etapa de testes?|responda (o|os|ao|aos) testes?|"
    r"gravar (um |o )?video|video de apresentacao|envie (um |o )?video|grave (um |o )?video)\b"
)
_ALREADY = re.compile(r"\b(voce ja se candidatou|candidatura ja (foi )?realizada|"
                      r"you have already applied)\b")


def blocked_reason(text: str) -> str | None:
    """Why a step must be left to you: a test or a video, or an application already sent."""
    plain = normalize(text)
    if _ALREADY.search(plain):
        return "a Gupy diz que você já se candidatou a esta vaga"
    if _TEST.search(plain):
        return "esta etapa tem um teste ou um vídeo, que é com você"
    return None


def apply(
    job_url: str,
    resolve_field: Callable[[Field], Resolution],
    *,
    user_data_dir: Path,
    screenshot_path: Path,
    wait: Callable[[str], str] = input,
    log: Callable[[str], None] = print,
    learn: Callable[[Field, str], None] = lambda item, value: None,
    debug_dir: Path | None = None,
) -> Outcome:
    """Fill the Gupy application of one job and stop before sending."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        context = open_browser(playwright, user_data_dir)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(job_url, wait_until="domcontentloaded")
            reject_cookies(page)
            button = page.get_by_role("button", name=APPLY).or_(
                page.get_by_role("link", name=APPLY)).first
            try:
                button.wait_for(timeout=15000)
            except Exception:
                message = f"não achei o botão de candidatura; abra a vaga na janela: {job_url}"
                wait(f"{message}\npressione Enter para fechar ")
                return Outcome("external", message=message)
            button.click()
            page.wait_for_load_state("domcontentloaded")
            if LOGIN.search(page.url):
                wait("faça login na Gupy na janela do Chrome; quando o formulário da "
                     "candidatura aparecer, pressione Enter aqui ")
                page.wait_for_load_state("domcontentloaded")
            reject_cookies(page)
            main = page.locator("main").first
            container = main if main.count() else page.locator("body")
            return run_steps(page, container, resolve_field, buttons=BUTTONS,
                             screenshot_path=screenshot_path, wait=wait, log=log,
                             blocked=blocked_reason, learn=learn, debug_dir=debug_dir)
        finally:
            context.close()
