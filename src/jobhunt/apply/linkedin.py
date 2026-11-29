"""LinkedIn Easy Apply ("Candidatura simplificada"), assisted.

Chrome opens the job with the session in data/browser/ (log in once with
`jobhunt login linkedin`, or when asked; no password is stored), the shared loop
in forms.py fills what the answers know, waits for you on what they don't, and
stops at the send button with a screenshot. You review and click "Enviar".
LinkedIn's terms forbid automation: keep it to a few applications a day, with a
person at the screen.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from jobhunt.answers import Field, Resolution
from jobhunt.apply.forms import Buttons, Outcome, open_browser, reject_cookies, run_steps

LOGIN_URL = "https://www.linkedin.com/login"
EASY_APPLY = re.compile(r"candidatura simplificada|easy apply", re.IGNORECASE)
BUTTONS = Buttons(
    next=re.compile(r"avançar|próxim[oa]|continuar|revisar|next|continue|review",
                    re.IGNORECASE),
    submit=re.compile(r"enviar candidatura|submit application", re.IGNORECASE),
)
_LOGIN_PAGE = re.compile(r"/(login|authwall|checkpoint|uas/login)")
# Logged out, the job page is the public one, with these instead of your profile.
_SIGN_IN = re.compile(r"^(entrar|sign in|entre|iniciar sessão)$", re.IGNORECASE)


def logged_out(page) -> bool:
    if _LOGIN_PAGE.search(page.url):
        return True
    for role in ("link", "button"):
        if page.get_by_role(role, name=_SIGN_IN).count():
            return True
    return False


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
    """Fill the Easy Apply form of one job and stop before sending."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        context = open_browser(playwright, user_data_dir)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(job_url, wait_until="domcontentloaded")
            reject_cookies(page)
            if logged_out(page):
                wait("você não está logado no LinkedIn: faça login na janela do Chrome e "
                     "pressione Enter aqui ")
                page.goto(job_url, wait_until="domcontentloaded")
            button = page.get_by_role("button", name=EASY_APPLY).first
            try:
                button.wait_for(timeout=15000)
            except Exception:
                message = ("a vaga não tem candidatura simplificada; candidate-se pelo site "
                           f"da empresa: {job_url}")
                wait(f"{message}\na janela fica aberta para você ver; pressione Enter para "
                     "fechar ")
                return Outcome("external", message=message)
            button.click()
            dialog = page.get_by_role("dialog").first
            dialog.wait_for(timeout=15000)
            return run_steps(page, dialog, resolve_field, buttons=BUTTONS,
                             screenshot_path=screenshot_path, wait=wait, log=log,
                             learn=learn, debug_dir=debug_dir)
        finally:
            context.close()
