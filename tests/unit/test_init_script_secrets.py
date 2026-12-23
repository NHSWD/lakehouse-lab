"""No init script puts a password, key or token in a process argument (#335). Stub tools, no Docker needed."""

import importlib.util
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "deploy" / "config"
SHELLS = [s for s in ("sh", "bash", "dash") if shutil.which(s)]
ODD = r"""a b"c\d'$(id)&;"""  # characters that curl config, JSON/YAML quoting or a shell could mangle

# records its arguments in argv.log and everything it was fed (stdin, fd 3) in fed.log
CURL = r"""#!/bin/sh
printf '%s\n' "$*" >> "$LOG/argv.log"
prev=
for a in "$@"; do
  case "$prev $a" in
    "-K -"|"--data-binary @-"|"--data-urlencode client_secret@-") cat >> "$LOG/fed.log"; echo >> "$LOG/fed.log" ;;
    "-H @/dev/fd/3") cat <&3 >> "$LOG/fed.log" ;;
  esac
  prev=$a
done
case "$*" in
  *oauth/tokens*) printf '{"access_token":"TOKEN-SENTINEL"}' ;;
  *) printf 200
     case "$*" in *management/v1/catalogs/*)
       out=; for a in "$@"; do [ "$out" = next ] && printf '{"entityVersion":1}' > "$a"
       out=; if [ "$a" = -o ]; then out=next; fi; done ;;
     esac ;;
esac
"""


def stub(tmp_path: Path, name: str, body: str) -> None:
    (tmp_path / name).write_text(body)
    (tmp_path / name).chmod(0o755)


def run(tmp_path: Path, shell: str, script: Path, env: dict) -> subprocess.CompletedProcess:
    env = {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "LOG": str(tmp_path), **env}
    return subprocess.run([shell, str(script)], env=env, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("shell", SHELLS)
def test_catalog_init_keeps_keys_and_tokens_out_of_curl_arguments(tmp_path, shell):
    stub(tmp_path, "curl", CURL)
    secrets = {
        name: f"{name}-SENTINEL"
        for name in (
            "S3_ADMIN_SECRET_KEY",
            "POLARIS_ROOT_CLIENT_SECRET",
            "POLARIS_PIPELINE_CLIENT_SECRET",
            "POLARIS_DATA_SCIENTIST_CLIENT_SECRET",
        )
    }
    plain = (
        "POLARIS_URL S3_ENDPOINT S3_REGION POLARIS_CATALOG S3_BUCKET_LANDING S3_BUCKET_WAREHOUSE S3_BUCKET_CHECKPOINTS "
        "POLARIS_PIPELINE_PRINCIPAL POLARIS_ROOT_CLIENT_ID POLARIS_PIPELINE_CLIENT_ID "
        "POLARIS_DATA_SCIENTIST_CLIENT_ID"
    ).split()
    env = {**{n: n.lower() for n in plain}, **secrets, "S3_ADMIN_ACCESS_KEY": 'key"\\id'}

    r = run(tmp_path, shell, CONFIG / "polaris" / "catalog-init.sh", env)

    assert r.returncode == 0, r.stderr
    argv, fed = (tmp_path / "argv.log").read_text(), (tmp_path / "fed.log").read_text()
    for value in [*secrets.values(), "TOKEN-SENTINEL", env["S3_ADMIN_ACCESS_KEY"]]:
        assert value not in argv
    assert 'user = "key\\"\\\\id:S3_ADMIN_SECRET_KEY-SENTINEL"' in fed
    assert "Authorization: Bearer TOKEN-SENTINEL" in fed
    for value in secrets.values():
        assert value in fed


@pytest.mark.parametrize("shell", SHELLS)
def test_postgres_init_keeps_passwords_out_of_psql_arguments(tmp_path, shell):
    stub(tmp_path, "psql", '#!/bin/sh\nprintf \'%s\\n\' "$*" > "$LOG/argv.log"\ncat > "$LOG/fed.log"\n')
    env = {"POSTGRES_USER": "postgres", "POLARIS_DB_PASSWORD": "pw-one", "DAGSTER_DB_PASSWORD": "pw-two"}

    r = run(tmp_path, shell, CONFIG / "postgres" / "init.sh", env)

    assert r.returncode == 0, r.stderr
    argv, sql = (tmp_path / "argv.log").read_text(), (tmp_path / "fed.log").read_text()
    assert "pw-" not in argv and "pw-" not in sql
    assert "\\getenv polaris_pw POLARIS_DB_PASSWORD" in sql and "\\getenv dagster_pw DAGSTER_DB_PASSWORD" in sql


def test_no_password_option_or_password_variable_in_init_commands():
    files = [*ROOT.glob("deploy/k8s/*/values.yaml"), *ROOT.glob("deploy/config/**/*.sh"), *ROOT.glob("scripts/*.sh")]
    bad = re.compile(r"""--password\b|--user[ =]"?\$|-v \w+="?\$\{?\w*(PASSWORD|SECRET|KEY)""")
    assert [f"{f.relative_to(ROOT)}: {m.group()}" for f in files for m in bad.finditer(f.read_text())] == []


def load_create_users():
    spec = importlib.util.spec_from_file_location("create_users", CONFIG / "superset" / "create_users.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Manager:
    def __init__(self, user=None, added=True):
        self.user, self.added, self.calls = user, added, []

    def find_user(self, username):
        return self.user

    def find_role(self, name):
        return f"role:{name}"

    def add_user(self, *args, **kwargs):
        self.calls.append(("add", *args, kwargs["password"]))
        return self.added

    def reset_password(self, user_id, password):
        self.calls.append(("reset", user_id, password))


def test_superset_users_are_created_or_get_the_password_again():
    create_users = load_create_users()
    env = {"SUPERSET_ADMIN_PASSWORD": "a", "SUPERSET_OM_PASSWORD": "o"}

    new = Manager()
    assert create_users.ensure_user(new, "svc-om", env) == "created"
    assert new.calls == [("add", "svc-om", "Open", "Metadata", "svc-om@superset.local", "role:Alpha", "o")]

    existing = Manager(user=SimpleNamespace(id=7))
    assert create_users.ensure_user(existing, "admin", env) == "password set"
    assert existing.calls == [("reset", 7, "a")]

    with pytest.raises(SystemExit):
        create_users.ensure_user(Manager(added=False), "admin", env)
