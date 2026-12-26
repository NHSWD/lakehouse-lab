"""Imports the dashboards in assets/ into Superset (run by superset-init, after `superset init`).

assets/ is a Superset export (assets ZIP layout, unpacked): database, datasets, charts and dashboards as YAML. The
import overwrites by UUID, so the repo wins over edits made in the UI; `superset import-dashboards` would not do that
(it never overwrites charts, datasets or databases). The Cube SQL password is not in the files. The `${...}`
placeholders in them are filled from the environment.
Gamma (business_user) has no data access by default; it is granted the `cube_sql` database so it can open the
dashboards. The data itself is scoped by Trino, which runs every query as the logged-in persona.
The `Audit` role (the auditor, ADR-0007 s5a) is Gamma without any data access, plus the `trino_audit` database; the
audit dashboard is limited to that role (DASHBOARD_RBAC).
"""

import os
from pathlib import Path

ASSETS = Path("/app/assets")
DATABASE_FILE = "databases/cube_sql.yaml"
PLACEHOLDERS = ("CPORT_CUBE_SQL", "CPORT_TRINO_HTTPS", "POLARIS_CATALOG")
AUDIT_ROLE, AUDIT_DATABASE, AUDIT_SLUG = "Audit", "trino_audit", "audit"
# permissions that open data; the Audit role takes none of them from Gamma (Gamma holds `cube_sql` here)
DATA_ACCESS = frozenset(
    f"{scope}_access"
    for scope in ("database", "datasource", "schema", "catalog", "all_database", "all_datasource", "all_query")
)


def contents(root: Path = ASSETS, env=os.environ) -> dict[str, str]:
    """Relative path -> YAML text, with the placeholders filled."""
    found = {}
    for p in sorted(root.rglob("*.yaml")):
        text = p.read_text()
        for name in PLACEHOLDERS:
            if "${" + name + "}" in text:
                text = text.replace("${" + name + "}", env[name])
        found[p.relative_to(root).as_posix()] = text
    return found


def database_access(security_manager, database):
    """The permission to use one database, created if the import did not."""
    permission = security_manager.add_permission_view_menu("database_access", database.perm)
    return permission or security_manager.find_permission_view_menu("database_access", database.perm)


def audit_role(security_manager, database):
    """The role of the auditor. Its permissions are set again on every run, so the repo wins over the UI."""
    role = security_manager.add_role(AUDIT_ROLE)
    base = security_manager.find_role("Gamma").permissions
    role.permissions = [p for p in base if p.permission.name not in DATA_ACCESS]
    role.permissions.append(database_access(security_manager, database))
    return role


def main() -> None:
    from superset.app import create_app

    app = create_app()
    with app.test_request_context():
        from flask import g
        from superset import db, security_manager
        from superset.commands.importers.v1.assets import ImportAssetsCommand
        from superset.models.core import Database
        from superset.models.dashboard import Dashboard

        g.user = security_manager.find_user("admin")
        ImportAssetsCommand(contents(), passwords={DATABASE_FILE: os.environ["CUBE_SQL_PASSWORD"]}).run()
        database = db.session.query(Database).filter_by(database_name="cube_sql").one()
        security_manager.add_permission_role(
            security_manager.find_role("Gamma"), database_access(security_manager, database)
        )
        audit = db.session.query(Database).filter_by(database_name=AUDIT_DATABASE).one()
        dashboard = db.session.query(Dashboard).filter_by(slug=AUDIT_SLUG).one()
        dashboard.roles = [audit_role(security_manager, audit)]
        db.session.commit()
        print("superset: dashboards imported; Gamma may read cube_sql; the audit dashboard is for the Audit role")


if __name__ == "__main__":
    main()
