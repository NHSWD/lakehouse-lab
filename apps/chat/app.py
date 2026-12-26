"""Streamlit chat (ADR-0008 s6): Keycloak login, then an answer with the generated Cube query and the persona.

The persona comes from the `roles` claim of the validated ID token (`chat-<persona>`); the auditor is refused here,
before any Cube token exists, and again by Cube. Needs `[auth]` secrets, written by launch.py.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import streamlit as st  # noqa: E402
from langgraph.errors import GraphRecursionError  # noqa: E402

import featureflags  # noqa: E402
from ai.agent import tracing  # noqa: E402
from ai.agent.cube import CubeClient, CubeError  # noqa: E402
from ai.agent.graph import ask, new_session  # noqa: E402
from ai.agent.personas import PersonaError, persona_from_roles  # noqa: E402
from ai.llm.factory import get_chat_model, get_embeddings  # noqa: E402
from ai.rag.store import get_store, make_retriever  # noqa: E402
from apps.chat.signin import FAILED_COOKIE  # noqa: E402


@st.cache_resource
def runtime():
    """Built once per process: retriever and Cube client. The model and tracing follow their flags per question."""
    return make_retriever(get_store(get_embeddings())), CubeClient.from_env()


def sign_in() -> None:
    """Signs in by itself (#449), except after a sign-in that failed, which would loop, and while signing out: that
    redirect and a new sign-in would race."""
    if st.session_state.get("signing_out"):
        return
    if st.context.cookies.get(FAILED_COOKIE):
        st.error("Sign-in with Keycloak failed.")
        st.button("Log in with Keycloak", on_click=st.login)
        return
    st.login()


def sign_out() -> None:
    st.session_state.signing_out = True
    st.logout()  # /auth/logout, which signin.py ends on the "sign out everywhere" page


def main() -> None:
    st.set_page_config(page_title="Data chat", layout="centered")
    st.title("Data chat")
    if not st.user.is_logged_in:
        sign_in()
        return
    try:
        persona = persona_from_roles(st.user.get("roles"))
    except PersonaError as e:
        st.error(str(e))
        st.button("Log out", on_click=sign_out)
        return
    st.caption(f"Signed in as {st.user.get('preferred_username', '?')} - persona: {persona}")
    st.button("Log out", on_click=sign_out)
    question = st.chat_input("Ask about revenue, orders, funnel ...")
    if not question:
        return
    st.chat_message("user").write(question)
    try:
        with tracing.scope(tracing.CHAT_PROJECT):
            answer(question, persona)
    except featureflags.FlagsUnavailable as e:
        st.error(f"{e}. Nothing was sent")


def answer(question: str, persona: str) -> None:
    retrieve, cube = runtime()
    with st.chat_message("assistant"), st.spinner("Thinking ..."):
        try:
            model = get_chat_model()
        except RuntimeError as e:  # the provider flag names one whose API key is missing
            st.error(str(e))
            return
        try:
            turn = ask(question, new_session(persona, retrieve, cube), model)
        except (CubeError, PermissionError) as e:
            st.error(str(e))
            return
        except GraphRecursionError:
            st.error("I could not finish that question: the model kept calling tools. Please rephrase it.")
            return
        st.write(turn.answer)
        st.caption(f"Persona: {turn.persona} - {turn.latency_s}s")
        for q in turn.queries:
            st.code(json.dumps(q, indent=2), language="json")


main()
