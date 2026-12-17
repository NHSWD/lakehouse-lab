"""Imports the dashboards in assets/ into Superset (run by superset-init, after `superset init`).

assets/ is a Superset export (assets ZIP layout, unpacked): database, datasets, charts and dashboards as YAML. The
import overwrites by UUID, so the repo wins over edits made in the UI; `superset import-dashboards` would not do that
(it never overwrites charts, datasets or databases). The Cube SQL password is not in the files. `${CPORT_CUBE_SQL}` in
them is filled from the environment.
Gamma (business_user) has no data access by default; it is granted the `cube_sql` database so it can open the
dashboards. The data itself is scoped by Trino, which runs every query as the logged-in persona.
"""

import os
from pathlib import Path

ASSETS = Path("/app/assets")
DATABASE_FILE = "databases/cube_sql.yaml"


def contents(root: Path = ASSETS, env=os.environ) -> dict[str, str]:
    """Relative path -> YAML text, with the port placeholder filled."""
    return {
        p.relative_to(root).as_posix(): p.read_text().replace("${CPORT_CUBE_SQL}", env["CPORT_CUBE_SQL"])
        for p in sorted(root.rglob("*.yaml"))
    }


def main() -> None:
    from superset.app import create_app

    app = create_app()
    with app.test_request_context():
        from flask import g
        from superset import db, security_manager
        from superset.commands.importers.v1.assets import ImportAssetsCommand
        from superset.models.core import Database

        g.user = security_manager.find_user("admin")
        ImportAssetsCommand(contents(), passwords={DATABASE_FILE: os.environ["CUBE_SQL_PASSWORD"]}).run()
        database = db.session.query(Database).filter_by(database_name="cube_sql").one()
        permission = security_manager.add_permission_view_menu("database_access", database.perm)
        permission = permission or security_manager.find_permission_view_menu("database_access", database.perm)
        security_manager.add_permission_role(security_manager.find_role("Gamma"), permission)
        db.session.commit()
        print("superset: dashboards imported; Gamma may read cube_sql")


if __name__ == "__main__":
    main()
