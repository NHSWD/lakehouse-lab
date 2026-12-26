"""Every UI opens signed in and logs out everywhere (#449, ADR-0017): the parts that run without the app itself."""

import asyncio
import html
import json
import re
import sys
import types
from pathlib import Path

import pytest

from apps.chat import signin

ROOT = Path(__file__).resolve().parents[2]
SIGNOUT = "http://localhost:1/signout.html"


def answer(path: str, headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    """The headers the browser gets when the app behind the guard answers `path` with these."""
    sent = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 302, "headers": headers})

    async def send(message):
        sent.append(message)

    asyncio.run(signin.SignInGuard(app, SIGNOUT)({"type": "http", "path": path}, None, send))
    return sent[0]["headers"]


def test_the_chats_logout_ends_on_the_sign_out_page_and_keeps_its_cookie_clearing():
    cleared = (b"set-cookie", b'_streamlit_user=""; Max-Age=0')
    headers = answer("/auth/logout", [(b"location", b"http://localhost:8180/logout"), cleared])
    assert headers == [cleared, (b"location", SIGNOUT.encode())]


@pytest.mark.parametrize(
    "cookies, failed",
    [
        ([], True),  # Keycloak answered with an error
        ([b'_streamlit_user=""; expires=Thu, 01 Jan 1970'], True),  # the token exchange failed
        ([b'_streamlit_user=""; Max-Age=0', b"_streamlit_user=abc|def; Path=/"], False),
    ],
)
def test_a_sign_in_without_a_user_is_marked_so_that_it_is_not_repeated(cookies, failed):
    headers = answer("/oauth2callback", [(b"set-cookie", c) for c in cookies])
    mark = headers[-1][1].decode()
    assert mark.startswith(f"{signin.FAILED_COOKIE}=1;")
    assert ("Max-Age=60;" if failed else "Max-Age=0;") in mark


def test_other_requests_pass_unchanged():
    headers = [(b"location", b"/x")]
    assert answer("/", headers) == headers


class User(dict):
    is_logged_in = False


@pytest.mark.parametrize(
    "cookies, state, starts, button",
    [
        ({}, {}, True, False),
        ({signin.FAILED_COOKIE: "1"}, {}, False, True),
        ({}, {"signing_out": True}, False, False),
    ],
)
def test_the_chat_signs_in_by_itself_except_after_a_failure_and_while_signing_out(
    monkeypatch, cookies, state, starts, button
):
    """apps/chat/app.py with a stand-in Streamlit."""
    calls = []
    st = types.ModuleType("streamlit")
    st.user = User()
    st.context = types.SimpleNamespace(cookies=cookies)
    st.session_state = types.SimpleNamespace(get=state.get)
    st.cache_resource = lambda f: f
    st.login = lambda: calls.append("login")
    st.button = lambda *a, **k: calls.append("button")
    st.set_page_config = st.title = st.error = lambda *a, **k: None
    source = (ROOT / "apps/chat/app.py").read_text()
    body = source[source.index("def sign_in()") : source.index("def sign_out()")]
    scope = {"st": st, "FAILED_COOKIE": signin.FAILED_COOKIE}
    exec(body, scope)  # noqa: S102
    scope["sign_in"]()
    assert calls == (["login"] if starts else []) + (["button"] if button else [])


@pytest.fixture
def superset_guard(monkeypatch):
    """`sign_in_without_a_click` of the Superset image's settings, with stand-ins for Flask."""
    request = types.SimpleNamespace(method="GET", path="/login/", args={"next": "/superset/dashboard/sales/"})
    session: dict = {}
    user = types.SimpleNamespace(is_authenticated=False)
    denied = "Access is Denied"
    for name, attributes in (
        ("flask_appbuilder", {}),
        ("flask_appbuilder.const", {"FLAMSG_ERR_SEC_ACCESS_DENIED": denied}),
        ("flask_login", {"current_user": user}),
    ):
        module = types.ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    source = (ROOT / "deploy/images/superset/superset_config.py").read_text()
    body = source[source.index("def sign_in_without_a_click") : source.index("def FLASK_APP_MUTATOR")]
    scope = {
        "escape": html.escape,
        "request": request,
        "session": session,
        "redirect": lambda url: url,
        "url_for": lambda endpoint, **values: (endpoint, values),
    }
    exec(body, scope)  # noqa: S102
    return scope["sign_in_without_a_click"], request, session, user, denied


def test_supersets_login_page_goes_to_keycloak_with_the_page_that_was_asked_for(superset_guard):
    guard, _, session, _, denied = superset_guard
    want = ("AuthOAuthView.login", {"provider": "keycloak", "next": "/superset/dashboard/sales/"})
    assert guard() == want
    session["_flashes"] = [("danger", denied)]  # on the way from a protected page
    assert guard() == want


def test_supersets_login_page_shows_a_sign_in_error_instead_of_looping(superset_guard):
    guard, request, session, user, _ = superset_guard
    session["_flashes"] = [("error", "<denied>")]
    page = guard()
    assert "&lt;denied&gt;" in page and "Sign in with Keycloak" in page
    assert session == {}  # shown once: the next visit signs in again
    user.is_authenticated = True
    assert guard() is None
    user.is_authenticated, request.path = False, "/login/keycloak"
    assert guard() is None


def test_grafana_and_jupyter_and_trino_are_set_up_for_it():
    objects = (ROOT / "scripts/kube/objects.py").read_text()
    assert '"GF_AUTH_GENERIC_OAUTH_AUTO_LOGIN": "true"' in objects
    assert '"GF_AUTH_SIGNOUT_REDIRECT_URL": f"http://localhost:{values[\'PORT_PORTAL\']}/signout.html"' in objects
    jupyter = (ROOT / "deploy/images/jupyter/jupyter_server_config.py").read_text()
    assert "logout_handler_class = SignOutEverywhere" in jupyter and "/signout.html" in jupyter
    superset = (ROOT / "deploy/images/superset/superset_config.py").read_text()
    assert re.search(r"^LOGOUT_REDIRECT_URL = .*PORT_PORTAL.*/signout\.html", superset, re.M)
    trino = (ROOT / "deploy/config/trino/config.properties").read_text()
    assert "oauth2.end-session-url=http://localhost:${ENV:PORT_KEYCLOAK}/realms/${ENV:KEYCLOAK_REALM}/" in trino
    realm = json.loads(re.sub(r"\$\{(\w+)\}", r"\1", (ROOT / "deploy/config/keycloak/realm.json").read_text()))
    (client,) = [c for c in realm["clients"] if c["clientId"] == "trino"]
    assert (
        client["attributes"]["post.logout.redirect.uris"] == "https://localhost:PORT_TRINO_HTTPS/ui/logout/logout.html"
    )
