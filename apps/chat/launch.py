"""Container entry point: write Streamlit's OIDC secrets from the environment, then start the chat (ADR-0008 s6).

Streamlit reads `[auth]` only from a secrets file. It goes to a private temp dir (0600), never the image or repo.
The cookie secret is random per start, so a restart logs everyone out. The issuer is the browser address (KC_HOSTNAME);
the discovery document is read over the container address and returns the back-channel token and JWKS
endpoints (KC_HOSTNAME_BACKCHANNEL_DYNAMIC), the same arrangement as Grafana (ADR-0006 s1).
"""

from __future__ import annotations

import json
import os
import secrets
import sys
from pathlib import Path

HOME = Path(os.environ.get("CHAT_HOME", "/tmp/chat"))


def auth_secrets(env) -> str:
    realm = env["KEYCLOAK_REALM"]
    q = json.dumps  # TOML basic strings accept JSON string escapes
    return "\n".join(
        [
            "[auth]",
            f"redirect_uri = {q(f'http://localhost:{env["PORT_CHAT"]}/oauth2callback')}",
            f"cookie_secret = {q(secrets.token_hex(32))}",
            f"client_id = {q('chat')}",
            f"client_secret = {q(env['KEYCLOAK_CLIENT_CHAT_SECRET'])}",
            f"server_metadata_url = {q(f'http://keycloak:{env["CPORT_KEYCLOAK"]}/realms/{realm}/.well-known/openid-configuration')}",
            'client_kwargs = { scope = "openid profile email", code_challenge_method = "S256" }',
            "",
        ]
    )


def main() -> None:
    (HOME / ".streamlit").mkdir(parents=True, exist_ok=True)
    target = HOME / ".streamlit" / "secrets.toml"
    target.touch(mode=0o600)
    target.write_text(auth_secrets(os.environ))
    os.chdir(HOME)  # Streamlit looks for .streamlit/secrets.toml in the working directory
    port = os.environ["CPORT_CHAT"]
    app = str(Path(__file__).resolve().parent / "server.py")
    os.execvp(
        sys.executable,
        [sys.executable, "-m", "streamlit", "run", app, "--server.address=0.0.0.0", f"--server.port={port}",
         "--server.headless=true", "--browser.gatherUsageStats=false"],
    )  # fmt: skip


if __name__ == "__main__":
    main()
