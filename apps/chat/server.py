"""What `streamlit run` serves: the chat (app.py) behind the sign-in guard (signin.py)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import streamlit as st  # noqa: E402
from starlette.middleware import Middleware  # noqa: E402

from apps.chat.signin import SignInGuard  # noqa: E402

app = st.App(
    Path(__file__).resolve().parent / "app.py",
    middleware=[Middleware(SignInGuard, signout_url=f"http://localhost:{os.environ['PORT_PORTAL']}/signout.html")],
)
