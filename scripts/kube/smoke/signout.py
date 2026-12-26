"""Smoke check of one sign-out for every UI (#447): what signout.html does, the way a browser does it."""

from __future__ import annotations

import base64
import hashlib
import html
import http.cookiejar
import json
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request

from ..portal import catalogue, signout_catalogue
from .base import NoRedirect, SmokeBase, script

# client -> (where its sign-in starts, a request that answers 200 only while signed in); "chat" has no such request
APPS = {
    "superset": ("/login/", "/api/v1/me/"),  # the login pages, which go to Keycloak by themselves (#449)
    "grafana": ("/login", "/api/user"),
    "oauth2-proxy-dagster": ("/oauth2/start?rd=/", "/oauth2/userinfo"),
    "oauth2-proxy-flipt": ("/oauth2/start?rd=/", "/oauth2/userinfo"),
    "oauth2-proxy-jupyter": ("/oauth2/start?rd=/", "/oauth2/userinfo"),
    "oauth2-proxy-portal": ("/oauth2/start?rd=/", "/oauth2/userinfo"),  # the overview page's own
    "chat": ("/auth/login?provider=", ""),
    # its server session, not the token the UI keeps: refresh answers only while the session is signed in (#450)
    "openmetadata": (
        "/api/v1/auth/login?redirectUri=http://localhost:{port}/auth/callback",
        "/api/v1/auth/refresh",
    ),
}
PERSONA = "data_engineer"  # the only one that every app signs in


class SignOutSmoke(SmokeBase):
    def sso_signout(self) -> None:
        """Signs one browser in to every running app, then signs it out: Keycloak first, then each logout URL."""
        running = {"core", "governance", *self.profiles}
        stopped = {
            s["client"] for s in catalogue(self.c.root, self.ports)["services"] if not set(s["profiles"]) <= running
        }
        listed = signout_catalogue(self.c.root, self.ports)["services"]
        apps = {s["client"]: s for s in listed if "logout" in s and s["client"] not in stopped}
        jar = http.cookiejar.CookieJar()
        starts = {
            client: f"http://localhost:{s['port']}" + APPS[client][0].format(port=s["port"])
            for client, s in apps.items()
        }
        if "chat" in starts:
            starts["chat"] += self.py("ai", "deploy/chat", script("chat_login_token.py")).strip()
        # the first sign-in fills in Keycloak's form, the others use its session
        first = next(iter(starts))
        status, url = self.keycloak_sign_in(starts[first], PERSONA, jar)
        if status != 200:
            self.fail(f"sign-out: sign-in to {first} ended with HTTP {status} at {url.split('?')[0]}")
        browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        for client, start in starts.items():
            if client != first:
                self.browse(browser, start)
        for client, service in apps.items():
            if not self.signed_in(jar, client, service):
                self.fail(f"sign-out: {service['name']} is not signed in before the sign-out")

        front = self.portal_ends_the_session(jar, browser)
        want = {f"http://localhost:{s['port']}{s['logout']}" for s in apps.values()}
        if not want <= front:
            self.fail(f"sign-out: Keycloak's logout page calls {sorted(front)}, not all of {sorted(want)}")
        quiet = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), NoRedirect())
        for client, service in apps.items():
            self.browse(quiet, f"http://localhost:{service['port']}{service['logout']}")
            if self.signed_in(jar, client, service):
                self.fail(f"sign-out: {service['name']} is still signed in after {service['logout']}")
        if "error=login_required" not in self.ask_silently(jar, browser)[0]:
            self.fail("sign-out: Keycloak still has a session")
        names = ", ".join(s["name"] for s in apps.values())
        self.ok(f"sign out everywhere: the Keycloak session ended, {names} signed out; the account page calls them too")

    def browse(self, opener: urllib.request.OpenerDirector, url: str) -> tuple[str, str]:
        """(final URL, body); an HTTP error status (a redirect not followed, a 403) is an answer too."""
        try:
            with opener.open(url, timeout=60) as r:
                return r.url, r.read().decode(errors="replace")
        except urllib.error.HTTPError as e:
            return e.url, ""
        except OSError as e:
            self.fail(f"sign-out: {url.split('?')[0]}: {e}")
            return "", ""

    def signed_in(self, jar: http.cookiejar.CookieJar, client: str, service: dict) -> bool:
        check = APPS[client][1]
        if not check:  # the chat keeps its user in this cookie
            return any(c.name == "_streamlit_user" and c.value.strip('"') for c in jar)
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), NoRedirect())
        try:
            with opener.open(f"http://localhost:{service['port']}{check}", timeout=30) as r:
                return r.status == 200
        except urllib.error.HTTPError:
            return False
        except OSError as e:
            self.fail(f"sign-out: {service['name']}: {e}")
            return False

    def ask_silently(self, jar: http.cookiejar.CookieJar, browser) -> tuple[str, str]:
        """The pages' question to Keycloak (client `portal`, prompt=none): the URL it returns on, and the verifier."""
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        query = {
            "response_type": "code",
            "client_id": "portal",
            "redirect_uri": self.url("portal", "/signout.html"),
            "scope": "openid",
            "prompt": "none",
            "state": "smoke",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        auth = f"/realms/{self.env['KEYCLOAK_REALM']}/protocol/openid-connect/auth?{urllib.parse.urlencode(query)}"
        url, _ = self.browse(browser, self.url("keycloak", auth))
        if not url.startswith(self.url("portal", "/signout.html?")):
            self.fail(
                f"sign-out: the `portal` client did not come back to the portal, but to {url.split('?')[0]} "
                "(a stack installed before #447 needs `python3 governance/apply_realm.py`)"
            )
        return url, verifier

    def portal_ends_the_session(self, jar: http.cookiejar.CookieJar, browser) -> set[str]:
        """What signout.html does at Keycloak; returns the URLs that Keycloak's logout page loads in frames."""
        url, verifier = self.ask_silently(jar, browser)
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("code")
        if not code:
            self.fail("sign-out: no code from Keycloak although a session is open")
        redirect = self.url("portal", "/signout.html")
        form = {
            "grant_type": "authorization_code",
            "client_id": "portal",
            "code": code[0],
            "redirect_uri": redirect,
            "code_verifier": verifier,
        }
        token_url = self.url("keycloak", f"/realms/{self.env['KEYCLOAK_REALM']}/protocol/openid-connect/token")
        token = json.loads(self.get(token_url, data=urllib.parse.urlencode(form).encode()))["id_token"]
        query = urllib.parse.urlencode({"id_token_hint": token, "post_logout_redirect_uri": redirect})
        end = self.url("keycloak", f"/realms/{self.env['KEYCLOAK_REALM']}/protocol/openid-connect/logout?{query}")
        _, page = self.browse(browser, end)
        return {html.unescape(src).split("?")[0] for src in re.findall(r'<iframe src="([^"]+)"', page)}
