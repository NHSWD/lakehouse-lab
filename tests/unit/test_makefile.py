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
    r = make("up", f"PROFILES={profiles}")
    assert r.returncode == 2
    assert "invalid PROFILES" in r.stdout


def test_up_validates_the_profiles_with_the_driver_in_the_makefile_directory(tmp_path):
    r = make("-n", "up", "PROFILES=etl", cwd=tmp_path)
    assert f'python3 -I "{ROOT / "scripts" / "k8s.py"}" normalize' in r.stdout
    assert "budget.py" not in r.stdout


def test_up_guard_works_from_another_cwd(tmp_path):
    r = make("up", "PROFILES=nope", cwd=tmp_path)
    assert r.returncode == 2
    assert "not available on Kubernetes" in r.stderr


def test_up_unknown_profile_is_usage_error_and_does_not_start_anything():
    r = make("up", "PROFILES=nope")
    assert r.returncode == 2
    assert "not available on Kubernetes" in r.stderr


def _root_env_state():
    env = ROOT / ".env"
    return env.read_bytes() if env.exists() else None


@pytest.mark.parametrize("target", [["up", "PROFILES=nope"], ["up", "PROFILES=etl; echo x"], ["test", "-n"]])
def test_failed_or_unrelated_targets_never_create_env(target):
    before = _root_env_state()
    make(*target)
    assert _root_env_state() == before


def test_generic_recipes_do_not_export_the_env_file_of_a_removed_stack(tmp_path):
    """Regression: a global export leaked into `make test` and broke a fresh checkout (no .env)."""
    probe = tmp_path / "probe.mk"
    probe.write_text("envdump:\n\t@env\n")
    r = make("-f", str(probe), "envdump")
    assert r.returncode == 0
    names = {line.split("=", 1)[0] for line in r.stdout.splitlines()}
    assert "COMPOSE_ENV_FILES" not in names
    assert "LAKEHOUSE_ENV_FILE" in names  # the one deliberate export (secrets path override)


def _trust_ca(tmp_path, ca):
    """Runs the real recipe with a fake `security` on PATH: the test never touches a keychain."""
    log = tmp_path / "security.log"
    fake = tmp_path / "security"
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{log}"\n')
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp_path)}
    cmd = ["make", "-f", str(ROOT / "Makefile"), "trust-ca", f"CA_PEM={ca}"]
    r = subprocess.run(cmd, capture_output=True, text=True, env=env)
    return r, log.read_text().splitlines() if log.exists() else []


def test_trust_ca_adds_the_ca_to_the_login_keychain_for_tls_only(tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("public certificate\n")
    r, argv = _trust_ca(tmp_path, ca)
    assert r.returncode == 0, r.stderr
    keychain = f"{tmp_path}/Library/Keychains/login.keychain-db"
    assert argv == ["add-trusted-cert", "-r", "trustRoot", "-p", "ssl", "-k", keychain, str(ca)]


def test_trust_ca_without_a_ca_file_changes_nothing(tmp_path):
    r, argv = _trust_ca(tmp_path, tmp_path / "ca.pem")
    assert r.returncode != 0 and "make up" in r.stdout
    assert not argv


def test_reset_refuses_without_confirmation(tmp_path):
    env = tmp_path / ".env"
    env.write_text("X=1\n")
    for extra in ([], ["CONFIRM=no"]):
        r = make("reset", f"LAKEHOUSE_ENV_FILE={env}", *extra)
        assert r.returncode == 2
        assert "CONFIRM=yes" in r.stdout
        assert env.read_text() == "X=1\n"


def test_reset_recipe_deletes_the_cluster_then_env(tmp_path):
    out = make("-n", "reset", "CONFIRM=yes", f"LAKEHOUSE_ENV_FILE={tmp_path / '.env'}").stdout
    assert "docker" not in out
    assert out.index('k8s.py" reset') < out.index('rm -f "$LAKEHOUSE_ENV_FILE"')


@pytest.mark.parametrize("cluster_rc", [1, 0])
def test_reset_needs_no_env_and_keeps_it_when_the_cluster_step_fails(tmp_path, cluster_rc):
    """Runs the real recipe against a fake K8S_PY; without .env it must still reach the cluster step (#277)."""
    k8s = tmp_path / "k8s.py"
    k8s.write_text(f"raise SystemExit({cluster_rc})\n")
    env = tmp_path / ".env"
    r = subprocess.run(
        ["make", "-f", str(ROOT / "Makefile"), "reset", "CONFIRM=yes", f"LAKEHOUSE_ENV_FILE={env}", f"K8S_PY={k8s}"],
        capture_output=True,
        text=True,
    )
    assert (r.returncode != 0) == bool(cluster_rc), r.stderr
    env.write_text("X=1\n")
    r = subprocess.run(
        ["make", "-f", str(ROOT / "Makefile"), "reset", "CONFIRM=yes", f"LAKEHOUSE_ENV_FILE={env}", f"K8S_PY={k8s}"],
        capture_output=True,
        text=True,
    )
    assert env.exists() == bool(cluster_rc), r.stderr


def test_doctor_json_output_stays_valid_with_the_cluster_checks(tmp_path):
    k8s = tmp_path / "k8s.py"
    k8s.write_text("print('k8s doctor: ok')\n")
    r = make("-s", "doctor", "DOCTOR_ARGS=--json", f"K8S_PY={k8s}")
    json.loads(r.stdout)
    assert "k8s doctor: ok" in r.stderr


@pytest.mark.parametrize("pr", ["1; echo INJECTED", "$(echo INJECTED)", "1 2", "abc", "", "-1"])
def test_update_pr_rejects_non_digit_pr(pr):
    r = make("update-pr", f"PR={pr}")
    assert r.returncode == 2
    assert "INJECTED" not in r.stdout.replace("make update-pr PR=<n>", "")


def test_demo_m2_installs_etl_then_runs_the_demo():
    r = make("-n", "demo-m2", "ORDERS=1000")
    assert r.returncode == 0
    assert "tests.e2e.demo_m2" in r.stdout and '--orders "$ORDERS"' in r.stdout
    assert r.stdout.index("up PROFILES=etl") < r.stdout.index("tests.e2e.demo_m2")
    assert "demo-m2" in make("help").stdout


def test_demo_m2_leaves_the_profile_set_to_k8s_py(tmp_path, monkeypatch):
    """#341: k8s.py adds governance to etl, so demo-m2 asks for etl only and never talks to kubectl itself."""
    kubectl = tmp_path / "kubectl"
    kubectl.write_text("#!/bin/sh\necho 'connection refused' >&2\nexit 1\n")
    kubectl.chmod(0o755)
    stub = tmp_path / "k8s.py"
    calls = tmp_path / "calls"
    stub.write_text(f"import sys\nopen({str(calls)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n")
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    r = make("demo-m2", f"K8S_PY={stub}", "UV=true", f"LAKEHOUSE_ENV_FILE={tmp_path / '.env'}")
    assert r.returncode == 0, r.stderr
    assert calls.read_text() == "normalize --profiles etl\nup --profiles etl\n"


@pytest.mark.parametrize(
    ("target", "profiles"),
    [("demo-m3", "etl,governance"), ("demo-m4", "etl,governance,bi,obs"), ("demo-m5", "etl,governance,bi,ai")],
)
def test_demo_installs_its_profiles_then_runs(target, profiles):
    r = make("-n", target, "ORDERS=1000")
    assert r.returncode == 0
    assert r.stdout.index(profiles) < r.stdout.index(f"tests.e2e.{target.replace('-', '_')}")
    assert '--orders "$ORDERS"' in r.stdout
    assert target in make("help").stdout


@pytest.mark.parametrize("target", [f"demo-m{n}" for n in range(1, 6)])
def test_demos_use_no_compose(target):
    assert "docker compose" not in make("-n", target).stdout.lower()


def test_demo_m7_runs_the_module_and_the_old_compose_targets_are_gone():
    out = make("-n", "demo-m7", "ORDERS=1000").stdout
    assert "tests.e2e.demo_m7" in out and "demo-m7" in make("help").stdout
    helped = make("help").stdout
    assert "compose" not in helped.lower() and "demo-m6" not in helped


def test_demo_m7_passes_orders_as_a_separate_argument():
    out = make("-n", "demo-m7", "ORDERS=1000").stdout
    assert 'tests.e2e.demo_m7 ${ORDERS:+--orders "$ORDERS"}' in out


def test_config_runs_the_page_of_the_makefile_directory(tmp_path):
    r = make("-n", "config", cwd=tmp_path)
    assert f"python3 -I {ROOT / 'scripts' / 'config_page.py'}" in r.stdout
