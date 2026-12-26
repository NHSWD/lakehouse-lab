"""JupyterLab's "Log Out" drops its own token cookie and ends on the "sign out everywhere" page (ADR-0017)."""

import os

from jupyter_server.auth.decorator import allow_unauthenticated
from jupyter_server.auth.logout import LogoutHandler


class SignOutEverywhere(LogoutHandler):
    @allow_unauthenticated
    def get(self):
        self.identity_provider.clear_login_cookie(self)
        self.redirect(f"http://localhost:{os.environ['PORT_PORTAL']}/signout.html")


c.IdentityProvider.logout_handler_class = SignOutEverywhere  # noqa: F821 - `c` comes from Jupyter's config loader
