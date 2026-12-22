"""Creates one local Superset user, or sets its password again (run by superset-init: `create_users.py admin|svc-om`).

`superset fab create-admin` takes the password only as an argument or a prompt, so the security manager is called
here and the password comes from the environment. `svc-om` needs `superset init` first (it creates the Alpha role).
"""

import os
import sys

# username -> (role, first name, last name, variable that holds the password)
USERS = {
    "admin": ("Admin", "Admin", "Admin", "SUPERSET_ADMIN_PASSWORD"),
    "svc-om": ("Alpha", "Open", "Metadata", "SUPERSET_OM_PASSWORD"),
}


def ensure_user(manager, username: str, env=os.environ) -> str:
    """Create the user, or reset the password of an existing one (its roles stay as they are)."""
    role_name, first, last, variable = USERS[username]
    password = env[variable]
    user = manager.find_user(username=username)
    if user:
        manager.reset_password(user.id, password)
        return "password set"
    role = manager.find_role(role_name)
    if not role or not manager.add_user(username, first, last, f"{username}@superset.local", role, password=password):
        raise SystemExit(f"superset: cannot create user {username} with role {role_name}")
    return "created"


def main(username: str) -> None:
    from superset.app import create_app

    app = create_app()
    with app.app_context():
        from superset import security_manager

        print(f"superset: user {username}: {ensure_user(security_manager, username)}")


if __name__ == "__main__":
    main(sys.argv[1])
