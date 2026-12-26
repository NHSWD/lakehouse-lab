"""Prints the short-lived token that the chat's own "Log in" button puts into its sign-in URL (st.login)."""

from streamlit.auth_util import encode_provider_token

print(encode_provider_token("default"))
