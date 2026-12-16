"""Superset settings (ADR-0007 s5). Variable values come from the container environment (Compose fills it from .env).

Keycloak login (FAB AUTH_OAUTH), role mapping and the `cube_sql` database are added by G4 and D12; until then the local
admin created by the init job is the only login.
"""

import os

SECRET_KEY = os.environ["SUPERSET_SECRET_KEY"]
SQLALCHEMY_DATABASE_URI = (
    f"postgresql+psycopg2://superset:{os.environ['SUPERSET_DB_PASSWORD']}"
    f"@{os.environ['SUPERSET_DB_HOST']}:{os.environ['SUPERSET_DB_PORT']}/{os.environ['SUPERSET_DB_NAME']}"
)
# one worker, sync SQL Lab, no Redis or Celery (ADR-0007 s5)
WTF_CSRF_ENABLED = True
TALISMAN_ENABLED = False
SUPERSET_WEBSERVER_TIMEOUT = 120
