"""Imports the dashboards in assets/ into Superset (run by superset-init, after `superset init`).

assets/ is a Superset export (assets ZIP layout, unpacked): database, datasets, charts and dashboards as YAML. The
import overwrites by UUID, so the repo wins over edits made in the UI; `superset import-dashboards` would not do that
(it never overwrites charts, datasets or databases). The Cube SQL password is not in the files. The `${...}`
placeholders in them are filled from the environment.
Gamma (business_user) has no data access by default; it is granted the `cube_sql` database so it can open the
dashboards. The data itself is scoped by Trino, which runs every query as the logged-in persona.
The `Builder` role (the personas with `superset-alpha`) is Alpha, and the `Audit` role (the auditor, ADR-0007 s5a) is
Gamma, both without any data access of their own: Builder gets `cube_sql`, Audit gets `trino_audit`. The audit
dashboard is limited to Audit (DASHBOARD_RBAC).
What an earlier Admin may have left is undone on every run (`reset_grants`, `reset_audit`).
"""

import os
from pathlib import Path

import yaml
from create_users import USERS

ASSETS = Path("/app/assets")
DATABASE_FILE = "databases/cube_sql.yaml"
PLACEHOLDERS = ("CPORT_CUBE_SQL", "CPORT_TRINO_HTTPS", "POLARIS_CATALOG")
AUDIT_ROLE, AUDIT_DATABASE, AUDIT_SLUG = "Audit", "trino_audit", "audit"
BUILDER_ROLE = "Builder"
# the roles a Keycloak login can hold (AUTH_ROLES_MAPPING in superset_config.py)
LOGIN_ROLES = frozenset({BUILDER_ROLE, AUDIT_ROLE, "Gamma", "sql_lab"})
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


def limited_role(security_manager, name: str, base: str, database):
    """`base` without any data access, plus one database. Set again on every run, so the repo wins over the UI."""
    role = security_manager.add_role(name)
    permissions = security_manager.find_role(base).permissions
    role.permissions = [p for p in permissions if p.permission.name not in DATA_ACCESS]
    role.permissions.append(database_access(security_manager, database))
    return role


def reset_grants(security_manager, users) -> None:
    """The local accounts hold their one role; every other account keeps only roles a Keycloak login can give, so no
    login stays Admin. The next login sets the roles of a persona again. Neither a user group nor the Public role
    (which every login holds) gives anything."""
    security_manager.find_role("Public").permissions = []
    for user in users:
        user.groups = []  # a group carries roles of its own, which a login does not replace
        if user.username in USERS:
            user.roles = [security_manager.find_role(USERS[user.username][0])]
        else:
            user.roles = [role for role in user.roles if role.name in LOGIN_ROLES]


def uuids(files: dict[str, str], kind: str) -> set[str]:
    return {str(yaml.safe_load(text)["uuid"]) for path, text in files.items() if path.startswith(f"{kind}/")}


def reset_audit(session, files, database, datasets, charts, dashboards, audit_role) -> None:
    """The repo alone says what is on the audit side: other datasets and charts on `trino_audit` are deleted, the
    repo's have no owner (only an Admin edits them), no other dashboard holds their charts or is shown to the Audit
    role."""
    database.encrypted_extra = None  # could name another token server; not part of the imported file
    database.server_cert = None
    ours = {kind: uuids(files, kind) for kind in ("datasets", "charts", "dashboards")}
    audit_datasets = {d.id for d in datasets if d.database_id == database.id}
    audit_charts = [c for c in charts if c.datasource_type == "table" and c.datasource_id in audit_datasets]
    for chart in charts:
        if chart in audit_charts:
            if str(chart.uuid) in ours["charts"]:
                chart.owners = []
            else:
                session.delete(chart)
    for dataset in datasets:
        if dataset.id in audit_datasets:
            if str(dataset.uuid) in ours["datasets"]:
                dataset.owners = []
            else:
                session.delete(dataset)
    for dashboard in dashboards:
        if dashboard.slug == AUDIT_SLUG and str(dashboard.uuid) in ours["dashboards"]:
            dashboard.owners, dashboard.roles = [], [audit_role]
        else:
            if audit_role in dashboard.roles:
                dashboard.roles = [role for role in dashboard.roles if role is not audit_role]
            if any(chart in audit_charts for chart in dashboard.slices):
                dashboard.slices = [chart for chart in dashboard.slices if chart not in audit_charts]


def main() -> None:
    from superset.app import create_app

    app = create_app()
    with app.test_request_context():
        from flask import g
        from superset import db, security_manager
        from superset.commands.importers.v1.assets import ImportAssetsCommand
        from superset.connectors.sqla.models import SqlaTable
        from superset.models.core import Database, DatabaseUserOAuth2Tokens
        from superset.models.dashboard import Dashboard
        from superset.models.slice import Slice

        g.user = security_manager.find_user("admin")
        files = contents()
        ImportAssetsCommand(files, passwords={DATABASE_FILE: os.environ["CUBE_SQL_PASSWORD"]}).run()
        database = db.session.query(Database).filter_by(database_name="cube_sql").one()
        security_manager.add_permission_role(
            security_manager.find_role("Gamma"), database_access(security_manager, database)
        )
        builder = limited_role(security_manager, BUILDER_ROLE, "Alpha", database)
        audit = db.session.query(Database).filter_by(database_name=AUDIT_DATABASE).one()
        auditors = limited_role(security_manager, AUDIT_ROLE, "Gamma", audit)
        objects = (db.session.query(model).all() for model in (SqlaTable, Slice, Dashboard))
        reset_audit(db.session, files, audit, *objects, auditors)
        reset_grants(security_manager, db.session.query(security_manager.user_model).all())
        # tokens stored before this run may be someone else's than the account's; each user authorizes once again
        db.session.query(DatabaseUserOAuth2Tokens).filter_by(database_id=audit.id).delete()
        db.session.commit()
        print(f"superset: dashboards imported; {builder.name} and Gamma read cube_sql; the audit side is reset")


if __name__ == "__main__":
    main()
