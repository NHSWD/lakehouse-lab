import json
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import budget as b

ROOT = Path(__file__).resolve().parents[2]
GIB = 2**30
TABLE = b.load_table()
FIXTURE = ROOT / "tests" / "fixtures" / "compose" / "docker-compose.yml"


def cfg(**services):
    """Rendered-config fixture: name=(profile, mem_limit); mem_limit None means absent."""
    return {
        "services": {n: {"profiles": [p], **({} if m is None else {"mem_limit": m})} for n, (p, m) in services.items()}
    }


def runner_for(config, rc=0, err="", calls=None):
    def run(argv, timeout):
        if calls is not None:
            calls.append(list(argv))
        return rc, json.dumps(config), err

    return run


def test_budget_table_matches_adr_0002():
    assert TABLE.limit_gib == 24
    assert TABLE.profiles == {"core": 6.25, "etl": 7, "governance": 6, "bi": 2.5, "ai": 2, "obs": 1.75}
    for name, profs in TABLE.combinations:
        assert "core" in profs
        assert sum(TABLE.profiles[p] for p in profs) <= TABLE.limit_gib, name


# ---- profile parsing


def test_core_always_included_and_ordered():
    assert b.parse_profiles("", TABLE) == ["core"]
    assert b.parse_profiles("obs, etl", TABLE) == ["core", "etl", "obs"]
    assert b.parse_profiles("etl,etl core", TABLE) == ["core", "etl"]


@pytest.mark.parametrize("raw", ["nope", "etl,ETL", "etl;ls", "$(id)", "../x", "-etl"])
def test_unknown_or_malformed_profile_is_usage_error(raw):
    with pytest.raises(b.UsageError):
        b.parse_profiles(raw, TABLE)


# ---- mem parsing


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (GIB, GIB),
        (str(GIB), GIB),
        ("2g", 2 * GIB),
        ("2GB", 2 * GIB),
        ("512m", 512 * 2**20),
        ("1.5g", 3 * GIB // 2),
        ("1024k", 2**20),
    ],
)
def test_parse_mem_valid(value, expected):
    assert b.parse_mem(value) == expected


@pytest.mark.parametrize("value", [None, 0, "0", -1, "", "g", "2x", True, [], {"a": 1}])
def test_parse_mem_invalid(value):
    assert b.parse_mem(value) is None


# ---- evaluate


def test_within_budget_passes_with_breakdown():
    r = b.evaluate(cfg(pg=("core", "4g"), spark=("etl", 7 * GIB)), ["core", "etl"], TABLE)
    assert r.ok and r.total == 11 * GIB
    assert r.per_profile == {"core": 4 * GIB, "etl": 7 * GIB}
    text = b.render_report(r)
    assert "core" in text and "etl" in text and "pg" in text and "11 GiB of 24 GiB" in text


def test_exactly_at_limit_passes_and_just_over_refuses():
    assert b.evaluate(cfg(a=("core", "24g")), ["core"], TABLE).ok
    r = b.evaluate(cfg(a=("core", "24g"), b=("etl", "1m")), ["core", "etl"], TABLE)
    assert not r.ok and "over budget" in b.render_report(r)


def test_over_budget_shows_per_profile_breakdown():
    r = b.evaluate(cfg(a=("core", "8g"), s=("etl", "8g"), g=("governance", "9g")), ["core", "etl", "governance"], TABLE)
    text = b.render_report(r)
    assert not r.ok
    assert "25 GiB of 24 GiB" in text and "1 GiB over budget" in text
    assert "governance" in text and "over)" in text  # governance 9 > its 6 budget


def test_service_without_mem_limit_is_refused_even_under_budget():
    r = b.evaluate(cfg(a=("core", "1g"), nolimit=("core", None)), ["core"], TABLE)
    assert not r.ok
    assert "nolimit" in b.render_report(r) and "mem_limit" in b.render_report(r)


@pytest.mark.parametrize("bad", [0, "0", "lots", True])
def test_invalid_mem_limit_is_refused(bad):
    assert not b.evaluate(cfg(a=("core", bad)), ["core"], TABLE).ok


def test_profileless_or_multi_profile_service_is_refused():
    config = {"services": {"a": {"mem_limit": "1g"}, "c": {"mem_limit": "1g", "profiles": ["core", "etl"]}}}
    r = b.evaluate(config, ["core"], TABLE)
    assert not r.ok and len(r.errors) == 2


def test_empty_config_is_refused():
    assert not b.evaluate({"services": {}}, ["core"], TABLE).ok
    assert not b.evaluate({}, ["core"], TABLE).ok


# ---- check / render with an injected runner


def test_check_passes_profile_flags_to_compose(tmp_path):
    f = tmp_path / "c.yml"
    f.write_text("")
    calls = []
    r = b.check("etl", TABLE, f, runner_for(cfg(a=("core", "1g")), calls=calls))
    assert r.ok
    assert calls == [
        ["docker", "compose", "-f", str(f), "--profile", "core", "--profile", "etl", "config", "--format", "json"]
    ]


@pytest.mark.parametrize(
    "runner",
    [
        lambda a, t: (1, "", "boom"),
        lambda a, t: (0, "not json", ""),
        lambda a, t: (0, "[]", ""),
    ],
)
def test_render_failures_are_usage_errors(runner, tmp_path):
    f = tmp_path / "c.yml"
    f.write_text("")
    with pytest.raises(b.UsageError):
        b.check("", TABLE, f, runner)


def test_missing_docker_and_missing_compose_file(tmp_path):
    f = tmp_path / "c.yml"
    f.write_text("")

    def nodocker(argv, timeout):
        raise FileNotFoundError

    with pytest.raises(b.UsageError, match="docker CLI"):
        b.check("", TABLE, f, nodocker)
    with pytest.raises(b.UsageError, match="not found"):
        b.check("", TABLE, tmp_path / "absent.yml", nodocker)


# ---- main exit codes


def test_main_exit_codes(tmp_path, capsys):
    f = tmp_path / "c.yml"
    f.write_text("")
    ok = runner_for(cfg(a=("core", "1g")))
    over = runner_for(cfg(a=("core", "25g")))
    base = ["--compose-file", str(f)]
    assert b.main([*base, "check", "--profiles", "core"], ok) == 0
    assert b.main([*base, "check", "--profiles", "core"], over) == 1
    assert b.main([*base, "check", "--profiles", "bogus"], ok) == 2
    assert b.main([*base, "normalize", "--profiles", "obs"], ok) == 0
    assert capsys.readouterr().out.strip().endswith("core,obs")


def test_smoke_runs_every_documented_combination(tmp_path):
    f = tmp_path / "c.yml"
    f.write_text("")
    calls = []
    assert b.main(["--compose-file", str(f), "smoke"], runner_for(cfg(a=("core", "1g")), calls=calls)) == 0
    assert len(calls) == len(TABLE.combinations) + 1 >= 5  # every combination, plus the all-profiles pass
    assert b.main(["--compose-file", str(f), "smoke"], runner_for(cfg(a=("core", "30g")))) == 1


def test_smoke_also_validates_all_profiles_with_wildcard(tmp_path):
    f = tmp_path / "c.yml"
    f.write_text("")
    calls = []
    assert b.main(["--compose-file", str(f), "smoke"], runner_for(cfg(a=("core", "1g")), calls=calls)) == 0
    assert calls[-1] == ["docker", "compose", "-f", str(f), "--profile", "*", "config", "--format", "json"]


def test_smoke_catches_misspelled_profile_outside_documented_combinations(tmp_path, capsys):
    f = tmp_path / "c.yml"
    f.write_text("")
    config = cfg(a=("core", "1g"), typo=("governence", "1g"))
    assert b.main(["--compose-file", str(f), "smoke"], runner_for(config)) == 1
    assert "unknown profile 'governence'" in capsys.readouterr().err


def test_all_profiles_pass_does_not_budget_the_total(tmp_path):
    f = tmp_path / "c.yml"
    f.write_text("")
    r = b.check_all_profiles(TABLE, f, runner_for(cfg(a=("core", "30g"))))
    assert r.errors == []


def test_tiny_services_do_not_display_as_zero():
    assert b._gib(0) == "0"
    assert b._gib(64 * 2**20) == "0.06"
    assert b._gib(2**20) == "<0.01"


# ---- end to end against real `docker compose config` (skipped without Docker)


def _compose_ok():
    if not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "compose", "version"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _compose_ok(), reason="needs docker compose")
def test_fixture_smoke_end_to_end():
    assert b.main(["--compose-file", str(FIXTURE), "smoke"]) == 0


# ---- replicas (scale / deploy.replicas)


def test_replicas_multiply_mem_limit_and_are_refused_over_budget():
    config = {
        "services": {
            "a": {"profiles": ["core"], "mem_limit": "6g", "deploy": {"replicas": 4}},
            "b": {"profiles": ["core"], "mem_limit": "1g", "scale": 5},
        }
    }
    r = b.evaluate(config, ["core"], TABLE)
    assert r.total == 29 * GIB and not r.ok
    text = b.render_report(r)
    assert "x 4 replicas" in text and "x 5 replicas" in text and "29 GiB of 24 GiB" in text


def test_scale_wins_over_deploy_replicas_and_default_is_one():
    svc = {"profiles": ["core"], "mem_limit": "1g"}
    assert b.effective_replicas({**svc, "scale": 2, "deploy": {"replicas": 9}}) == 2
    assert b.effective_replicas({**svc, "deploy": {"replicas": 3}}) == 3
    assert b.effective_replicas(svc) == 1
    assert b.effective_replicas({**svc, "deploy": {"resources": {}}}) == 1


@pytest.mark.parametrize("bad", [-1, "2", True, 1.5])
def test_invalid_replicas_are_refused(bad):
    config = {"services": {"a": {"profiles": ["core"], "mem_limit": "1g", "scale": bad}}}
    assert not b.evaluate(config, ["core"], TABLE).ok
