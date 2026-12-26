"""The Polaris Console's runtime files (ConfigMap `polaris-console`, #432): its nginx.conf and the config.js it reads,
with this stack's realm and ports."""

from __future__ import annotations

import json
from pathlib import Path


def console_files(root: Path, values: dict[str, str]) -> dict[str, str]:
    """The data of the ConfigMap: file name -> text. Both URLs are the ones the browser uses."""
    realm = values["KEYCLOAK_REALM"]
    config = {
        "VITE_POLARIS_REALM": values["POLARIS_REALM"],
        "VITE_OIDC_ISSUER_URL": f"http://localhost:{values['PORT_KEYCLOAK']}/realms/{realm}",
        "VITE_OIDC_CLIENT_ID": "polaris-console",
        "VITE_OIDC_REDIRECT_URI": f"http://localhost:{values['PORT_POLARIS_CONSOLE']}/auth/callback",
        "VITE_OIDC_SCOPE": "openid",
        "VITE_SIGNOUT_URL": f"http://localhost:{values['PORT_PORTAL']}/signout.html",  # its logout (ADR-0017)
    }
    nginx = (root / "deploy" / "config" / "polaris-console" / "nginx.conf").read_text()
    for name in ("POLARIS_URL", "PORT_KEYCLOAK"):
        nginx = nginx.replace(f"${{{name}}}", values[name])
    return {"nginx.conf": nginx, "config.js": f"window.APP_CONFIG = {json.dumps(config)};\n"}
