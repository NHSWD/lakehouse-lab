"""Prints the short-lived token that the chat's own "Log in" button puts into its sign-in URL (st.login)."""

import os

os.chdir(os.environ.get("CHAT_HOME", "/tmp/chat"))  # where apps/chat/launch.py writes .streamlit/secrets.toml

from streamlit.auth_util import encode_provider_token  # noqa: E402

print(encode_provider_token("default"))
