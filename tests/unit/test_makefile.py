import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(not shutil.which("make") or not shutil.which("git"), reason="needs make and git")


def make(*args, cwd=ROOT):
    return subprocess.run(["make", "-f", str(ROOT / "Makefile"), *args], cwd=cwd, capture_output=True, text=True)


@pytest.mark.parametrize("pr", ["1; echo INJECTED", "$(echo INJECTED)", "1 2", "abc", "", "-1"])
def test_pr_ready_rejects_non_digit_pr(pr):
    r = make("pr-ready", f"PR={pr}")
    assert r.returncode == 2
    assert "INJECTED" not in r.stdout.replace("make pr-ready PR=<n>", "")


@pytest.mark.parametrize("base", ["x; echo INJECTED", "$(echo INJECTED)", "-x", "a b", "a`id`"])
def test_conventions_rejects_unsafe_base(base):
    r = make("conventions", f"BASE={base}")
    assert r.returncode == 2
    assert "invalid BASE" in r.stdout


def test_make_level_shell_expansion_is_the_documented_residual(tmp_path):
    """$(shell ...) runs at Make level and the Makefile cannot stop it; safety rests on exact-match allows."""
    marker = tmp_path / "pwn"
    r = make("pr-ready", f"PR=$(shell touch {marker})1")
    assert r.returncode != 0 or marker.exists()  # documents why `make pr-ready PR=*` is not in the allow list
    assert marker.exists()


@pytest.mark.parametrize("args", ["--strict; echo INJECTED", "$$(echo INJECTED)", "`id`", "a|b", "a>b", "'x'"])
def test_doctor_rejects_unsafe_args(args):
    r = make("doctor", f"DOCTOR_ARGS={args}")
    assert r.returncode == 2
    assert "invalid DOCTOR_ARGS" in r.stdout


def test_doctor_accepts_normal_args_in_dry_run():
    r = make("-n", "doctor", "DOCTOR_ARGS=--strict --profile core")
    assert "python3 -I scripts/doctor.py $DOCTOR_ARGS" in r.stdout


def test_pr_ready_dry_run_does_not_expand_input():
    r = make("-n", "pr-ready", "PR=1; echo INJECTED")
    assert 'python3 scripts/pr_ready.py "$PR"' in r.stdout
    assert "INJECTED" not in r.stdout


def test_stack_lock_is_shared_across_worktrees(tmp_path):
    def git(*a, cwd):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True, capture_output=True
        )

    main, other = tmp_path / "main", tmp_path / "other"
    main.mkdir()
    git("init", "-q", "-b", "main", cwd=main)
    git("commit", "-q", "--allow-empty", "-m", "init", cwd=main)
    git("worktree", "add", "-q", "-b", "feature/other", str(other), cwd=main)

    assert make("stack-lock", cwd=main).returncode == 0
    second = make("stack-lock", cwd=other)
    assert second.returncode != 0 and "held by" in second.stdout
    assert make("stack-unlock", cwd=main).returncode == 0
    assert make("stack-lock", cwd=other).returncode == 0
    assert make("stack-unlock", cwd=other).returncode == 0
    assert not (main / ".git" / "stack-lock").exists()


@pytest.mark.parametrize("profiles", ["etl; echo INJECTED", "$$(echo INJECTED)", "`id`", "a|b", "a>b", "'x'"])
def test_up_rejects_unsafe_profiles(profiles):
    for target in ("up", "compose-up"):
        r = make(target, f"PROFILES={profiles}")
        assert r.returncode == 2
        assert "invalid PROFILES" in r.stdout


def test_up_runs_budget_py_from_the_makefile_directory(tmp_path):
    r = make("-n", "compose-up", "PROFILES=etl", cwd=tmp_path)
    assert f'python3 -I "{ROOT / "scripts" / "budget.py"}"' in r.stdout
    assert "-I scripts/budget.py" not in r.stdout


def test_up_guard_works_from_another_cwd(tmp_path):
    r = make("up", "PROFILES=nope", cwd=tmp_path)
    assert r.returncode == 2
    assert "unknown profile" in r.stderr


def test_up_unknown_profile_is_usage_error_and_does_not_start_anything():
    r = make("up", "PROFILES=nope")
    assert r.returncode == 2
    assert "unknown profile" in r.stderr


def _root_env_state():
    env = ROOT / ".env"
    return env.read_bytes() if env.exists() else None


@pytest.mark.parametrize("target", [["up", "PROFILES=nope"], ["up", "PROFILES=etl; echo x"], ["test", "-n"]])
def test_failed_or_unrelated_targets_never_create_env(target):
    before = _root_env_state()
    make(*target)
    assert _root_env_state() == before


def test_compose_env_files_is_not_in_the_environment_of_generic_recipes(tmp_path):
    """Regression: a global export leaked into `make test` and broke a fresh checkout (no .env).

    A probe target dumps the environment a recipe of this Makefile actually receives; a global `export` would show up.
    """
    probe = tmp_path / "probe.mk"
    probe.write_text("envdump:\n\t@env\n")
    r = make("-f", str(probe), "envdump")
    assert r.returncode == 0
    names = {line.split("=", 1)[0] for line in r.stdout.splitlines()}
    assert "COMPOSE_ENV_FILES" not in names
    assert "LAKEHOUSE_ENV_FILE" in names  # the one deliberate export (secrets path override)
    assert "COMPOSE_ENV_FILES" in make("-n", "compose-up", "PROFILES=etl").stdout  # but the compose recipes do set it


def test_generic_env_file_variable_does_not_redirect_secrets(tmp_path):
    good = tmp_path / "good.env"
    r = subprocess.run(
        ["make", "-f", str(ROOT / "Makefile"), "compose-up", "PROFILES=core", f"LAKEHOUSE_ENV_FILE={good}"]
        + ["COMPOSE_FILE_ABS=/nonexistent/x.yml"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env={**os.environ, "ENV_FILE": str(tmp_path / "evil.env")},
    )
    assert r.returncode != 0
    assert good.exists() and not (tmp_path / "evil.env").exists()


def test_reset_refuses_without_confirmation(tmp_path):
    env = tmp_path / ".env"
    env.write_text("X=1\n")
    for extra in ([], ["CONFIRM=no"]):
        r = make("reset", f"LAKEHOUSE_ENV_FILE={env}", *extra)
        assert r.returncode == 2
        assert "CONFIRM=yes" in r.stdout
        assert env.read_text() == "X=1\n"


def test_reset_recipe_removes_volumes_then_cluster_then_env(tmp_path):
    out = make("-n", "reset", "CONFIRM=yes", f"LAKEHOUSE_ENV_FILE={tmp_path / '.env'}").stdout
    assert 'COMPOSE_ENV_FILES="$LAKEHOUSE_ENV_FILE" docker compose' in out
    assert out.index("down -v") < out.index('k8s.py" reset') < out.index('rm -f "$LAKEHOUSE_ENV_FILE"')


@pytest.mark.parametrize(("docker_rc", "cluster_rc"), [(1, 0), (0, 1), (0, 0)])
def test_reset_keeps_env_when_a_step_fails(tmp_path, docker_rc, cluster_rc):
    """Runs the real recipe against stubs: a fake `docker` first on PATH, a fake K8S_PY and no compose file."""
    docker = tmp_path / "docker"
    docker.write_text(f"#!/bin/sh\nexit {docker_rc}\n")
    docker.chmod(0o755)
    k8s = tmp_path / "k8s.py"
    k8s.write_text(f"raise SystemExit({cluster_rc})\n")
    env = tmp_path / ".env"
    env.write_text("X=1\n")
    r = subprocess.run(
        ["make", "-f", str(ROOT / "Makefile"), "reset", "CONFIRM=yes", f"LAKEHOUSE_ENV_FILE={env}", f"K8S_PY={k8s}"]
        + ["COMPOSE_FILE_ABS=/nonexistent/x.yml"],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
    )
    failed = bool(docker_rc or cluster_rc)
    assert (r.returncode != 0) == failed, r.stderr
    assert env.exists() == failed


def test_doctor_json_output_stays_valid_with_the_cluster_checks(tmp_path):
    k8s = tmp_path / "k8s.py"
    k8s.write_text("print('k8s doctor: ok')\n")
    r = make("-s", "doctor", "DOCTOR_ARGS=--json", f"K8S_PY={k8s}")
    json.loads(r.stdout)
    assert "k8s doctor: ok" in r.stderr


def test_up_generates_env_at_the_overridden_path_only(tmp_path):
    env = tmp_path / ".env"
    before = _root_env_state()
    r = make(
        "compose-up", "PROFILES=core", f"LAKEHOUSE_ENV_FILE={env}", "COMPOSE_FILE_ABS=/nonexistent/docker-compose.yml"
    )
    assert r.returncode != 0  # guard refuses the missing compose file; docker is never reached
    assert env.exists() and oct(env.stat().st_mode & 0o777) == "0o600"
    assert _root_env_state() == before


@pytest.mark.parametrize("pr", ["1; echo INJECTED", "$(echo INJECTED)", "1 2", "abc", "", "-1"])
def test_update_pr_rejects_non_digit_pr(pr):
    r = make("update-pr", f"PR={pr}")
    assert r.returncode == 2
    assert "INJECTED" not in r.stdout.replace("make update-pr PR=<n>", "")


def test_demo_m2_starts_etl_then_runs_the_demo():
    r = make("-n", "demo-m2", "ORDERS=1000")
    assert r.returncode == 0
    assert "compose-up PROFILES" in r.stdout and "tests.e2e.demo_m2" in r.stdout
    assert r.stdout.index("profiles=etl") < r.stdout.index("tests.e2e.demo_m2")
    assert '--orders "$ORDERS"' in r.stdout


def test_demo_m2_keeps_governance_when_trino_runs_in_oauth2_mode():
    """#167: demo-m2 must not restart Trino with TRINO_AUTH=none under a running governance profile."""
    out = make("-n", "demo-m2").stdout
    assert "authentication.type=oauth2" in out and "profiles=etl,governance" in out
    assert out.index("authentication.type=oauth2") < out.index('compose-up PROFILES="$profiles"')


def test_demo_m2_is_listed_in_help():
    assert "demo-m2" in make("help").stdout


def test_demo_m3_starts_etl_and_governance_then_runs_the_demo():
    r = make("-n", "demo-m3", "ORDERS=1000")
    assert r.returncode == 0
    assert "PROFILES=etl,governance" in r.stdout and "tests.e2e.demo_m3" in r.stdout
    assert r.stdout.index("PROFILES=etl,governance") < r.stdout.index("tests.e2e.demo_m3")
    assert '--orders "$ORDERS"' in r.stdout
    assert "demo-m3" in make("help").stdout


def test_demo_m4_starts_the_four_profiles_then_runs_the_demo():
    r = make("-n", "demo-m4", "ORDERS=1000")
    assert r.returncode == 0
    assert "etl,governance,bi,obs" in r.stdout and "tests.e2e.demo_m4" in r.stdout
    assert r.stdout.index("etl,governance,bi,obs") < r.stdout.index("tests.e2e.demo_m4")
    assert "--group e2e" in r.stdout and '--orders "$ORDERS"' in r.stdout
    assert "demo-m4" in make("help").stdout


def test_demo_m5_starts_the_ai_profiles_then_runs_the_demo():
    r = make("-n", "demo-m5", "ORDERS=1000")
    assert r.returncode == 0
    assert "etl,governance,bi,ai" in r.stdout and "tests.e2e.demo_m5" in r.stdout
    assert r.stdout.index("etl,governance,bi,ai") < r.stdout.index("tests.e2e.demo_m5")
    assert "--group e2e" in r.stdout and '--orders "$ORDERS"' in r.stdout and "BI_SSO=true" in r.stdout
    assert "demo-m5" in make("help").stdout
