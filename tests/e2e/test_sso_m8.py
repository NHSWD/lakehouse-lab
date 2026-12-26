"""M8 (issues #449 and #450, ADR-0017): one Keycloak sign-in opens every UI, each UI's logout signs
out of all the others, and a failed sign-in is shown instead of being started again.

Needs the stack up with every profile, `make forward` running, and Chromium for Playwright:
    uv run --group e2e playwright install chromium
    uv run --group e2e pytest tests/e2e/test_sso_m8.py
Reads LAKEHOUSE_ENV_FILE (default: the repo-root .env). Not part of `make test` (testpaths is tests/unit).
"""

from __future__ import annotations

import re
import urllib.parse
from pathlib import Path

import pytest

from scripts.labconfig import load

pytest.importorskip("playwright")

from playwright.sync_api import expect  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
ENV = load()


def url(port: str, path: str = "/", scheme: str = "http") -> str:
    return f"{scheme}://localhost:{ENV[f'PORT_{port}']}{path}"


PERSONA = "data_engineer"  # the only one that every UI signs in; the chat then refuses it, signed in
TIMEOUT = 60_000  # ms
SIGNOUT = url("PORTAL", "/signout.html")
# UI -> (where it is opened, what only its signed-in page shows)
UIS = {
    "overview": (url("PORTAL"), lambda page: page.get_by_text(f"Signed in as {PERSONA}")),
    "superset": (url("SUPERSET"), lambda page: page.locator("#app .ant-menu").first),
    "grafana": (url("GRAFANA"), lambda page: page.get_by_role("button", name="Profile")),
    "chat": (url("CHAT"), lambda page: page.get_by_role("button", name="Log out")),
    "flipt": (url("FLIPT"), lambda page: page.locator("a[href='#/namespaces/default/flags']").first),
    "console": (url("POLARIS_CONSOLE"), lambda page: page.get_by_role("button", name=re.compile(PERSONA))),
    "dagster": (url("OAUTH2_PROXY_DAGSTER"), lambda page: page.get_by_role("link", name=re.compile("Runs"))),
    "jupyter": (
        url("OAUTH2_PROXY_JUPYTER", "/lab"),
        lambda page: page.locator("#password_input").or_(page.locator("#jp-MainMenu")).first,
    ),
    "openmetadata": (url("OPENMETADATA"), lambda page: page.get_by_test_id("ask-ai-user-menu-trigger")),
    "trino": (url("TRINO_HTTPS", "/ui/", "https"), lambda page: page.get_by_role("button", name="Settings")),
}
# the UIs "sign out everywhere" reaches: every one but Trino, whose cookie only its own logout drops
COVERED = tuple(name for name in UIS if name != "trino")


def keycloak_form(page):
    return page.locator("#kc-form-login #password")


def open_signed_in(page, name: str) -> None:
    """Opens a UI and waits for its signed-in page. Nothing is clicked and no password typed."""
    start, mark = UIS[name]
    page.goto(start)
    expect(mark(page).or_(keycloak_form(page)).first).to_be_visible(timeout=TIMEOUT)
    assert keycloak_form(page).count() == 0, f"{name} asks for the password"


def sign_in(page) -> None:
    """The one time the password is typed."""
    page.goto(UIS["overview"][0])
    page.fill("#username", PERSONA)
    page.fill("#password", ENV[f"KEYCLOAK_PERSONA_PASSWORD_{PERSONA.upper()}"])
    page.click("#kc-login")
    expect(UIS["overview"][1](page)).to_be_visible(timeout=TIMEOUT)


def jupyter_token(page) -> None:
    """JupyterLab's own second factor, asked once per browser until its logout."""
    if page.locator("#password_input").count():
        page.fill("#password_input", ENV["JUPYTER_TOKEN"])
        page.click("#login_submit")
    expect(page.locator("#jp-MainMenu")).to_be_visible(timeout=TIMEOUT)


def log_out(page, name: str) -> None:
    """The UI's own logout control, from its signed-in page."""
    open_signed_in(page, name)
    if name == "overview":
        page.get_by_role("link", name="Sign out everywhere").click()
    elif name in ("superset", "grafana"):  # the address behind "Logout" in their user menu
        page.goto(url(name.upper(), "/logout/" if name == "superset" else "/logout"))
    elif name == "openmetadata":
        page.get_by_test_id("ask-ai-user-menu-trigger").click()
        page.get_by_test_id("ai-user-menu-logout").click()
    elif name == "chat":
        page.get_by_role("button", name="Log out").click()
    elif name == "console":
        page.get_by_role("button", name=re.compile(PERSONA)).click()
        page.get_by_role("menuitem", name="Sign out").click()
    elif name == "jupyter":
        jupyter_token(page)
        page.locator("#jp-MainMenu").get_by_text("File", exact=True).click()
        page.get_by_role("menuitem", name="Log Out").click()


@pytest.fixture(scope="module")
def browser_context_args(browser_context_args):
    # Trino's certificate is the lab CA's, which Playwright's Chromium does not know
    return {**browser_context_args, "ignore_https_errors": True, "viewport": {"width": 1600, "height": 1000}}


def test_one_sign_in_opens_every_ui(page):
    sign_in(page)
    for name in UIS:
        open_signed_in(page, name)


@pytest.mark.parametrize("source", [n for n in COVERED if n not in ("dagster", "flipt")])  # no logout of their own
def test_a_logout_signs_out_of_every_other_ui(source, page):
    sign_in(page)
    for name in COVERED:
        open_signed_in(page, name)
    log_out(page, source)
    expect(page.locator("#headline")).to_have_text("Signed out", timeout=TIMEOUT)
    assert page.url.startswith(SIGNOUT), page.url
    for name in COVERED:
        page.goto(UIS[name][0])
        expect(keycloak_form(page), f"{name} is still signed in after the logout of {source}").to_be_visible(
            timeout=TIMEOUT
        )


def test_trinos_logout_ends_the_keycloak_session(page):
    sign_in(page)
    for name in UIS:
        open_signed_in(page, name)
    open_signed_in(page, "trino")
    page.get_by_role("button", name="Settings").click()
    page.get_by_role("menuitem", name="Logout").click()
    page.wait_for_url(re.compile("/ui/logout/"), timeout=TIMEOUT)
    for name in UIS:
        page.goto(UIS[name][0])
        expect(keycloak_form(page), f"{name} is still signed in after Trino's logout").to_be_visible(timeout=TIMEOUT)


# UI -> (where its sign-in starts, the request to intercept, the error it shows)
FAILING = {
    "superset": (url("SUPERSET", "/login/keycloak"), "**/login/keycloak*", "The request to sign in was denied"),
    "grafana": (url("GRAFANA", "/login/generic_oauth"), "**/login/generic_oauth", "Login provider denied"),
    "chat": (url("CHAT"), "**/auth/login?*", "Sign-in with Keycloak failed"),
    "openmetadata": (url("OPENMETADATA"), "**/api/v1/auth/login?*", "did not complete the sign-in"),
    "console": (url("POLARIS_CONSOLE"), "**/protocol/openid-connect/auth?*", "access_denied"),
}


@pytest.mark.parametrize("name", FAILING)
def test_a_failed_sign_in_is_shown_and_not_started_again(name, page):
    start, pattern, message = FAILING[name]
    asked: list[str] = []
    page.on("request", lambda r: asked.append(r.url) if "/openid-connect/auth?" in r.url else None)

    def refuse(route) -> None:
        """Answers the sign-in the way Keycloak does when it refuses one, without asking Keycloak."""
        target, headers = route.request.url, {}
        if "/openid-connect/auth?" not in target:  # the app's redirect to Keycloak: keep its state and cookies
            upstream = route.fetch(max_redirects=0)
            target, headers = upstream.headers["location"], upstream.headers
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(target).query))
        back = urllib.parse.urlencode({"error": "access_denied", "state": query["state"]})
        route.fulfill(status=302, headers={**headers, "location": f"{query['redirect_uri']}?{back}"})

    page.route(pattern, refuse)
    page.goto(start)
    expect(page.get_by_text(message).first).to_be_visible(timeout=TIMEOUT)
    page.wait_for_timeout(8000)  # longer than the console's own 3 s before it returns to its login page
    assert len(asked) <= 1, f"{name} asked Keycloak {len(asked)} times"
    expect(page.get_by_text(message).first).to_be_visible()
    assert keycloak_form(page).count() == 0
