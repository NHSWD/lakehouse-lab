"""Automatic sign-in and sign-out of the chat around Streamlit's own auth routes (#449, ADR-0008). Stdlib only."""

from __future__ import annotations

# set when a sign-in came back without a user: the page then shows the error instead of signing in again
FAILED_COOKIE = "_chat_login_failed"
USER_COOKIE = "_streamlit_user"  # Streamlit's own


def signed_in(cookies: list[str]) -> bool:
    """Whether these Set-Cookie headers leave the browser with a user (Streamlit also sends the cookie to clear it)."""
    pairs = (c.split(";", 1)[0].partition("=") for c in cookies)
    return any(name == USER_COOKIE and value.strip('"') for name, _, value in pairs)


class SignInGuard:
    """ASGI middleware: marks a failed sign-in, and ends the chat's logout on the "sign out everywhere" page."""

    def __init__(self, app, signout_url: str) -> None:
        self.app, self.signout_url = app, signout_url

    async def __call__(self, scope, receive, send) -> None:
        path = scope.get("path") if scope["type"] == "http" else None
        if path not in ("/oauth2callback", "/auth/logout"):
            await self.app(scope, receive, send)
            return

        async def answer(message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if path == "/auth/logout":
                    # not Streamlit's own end of the Keycloak session: the page does that and signs out every app
                    headers = [(k, v) for k, v in headers if k.lower() != b"location"]
                    headers.append((b"location", self.signout_url.encode()))
                else:
                    ok = signed_in([v.decode("latin-1") for k, v in headers if k.lower() == b"set-cookie"])
                    age = 0 if ok else 60
                    cookie = f"{FAILED_COOKIE}=1; Max-Age={age}; Path=/; SameSite=Lax; HttpOnly"
                    headers.append((b"set-cookie", cookie.encode()))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, answer)
