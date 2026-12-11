from scripts import pr_ready as p

HEAD = "a" * 40
OLD = "b" * 40

BODY = """## What changed
Added doctor.
## Acceptance criteria
- [x] Checks Docker — Evidence: tests/unit/test_doctor.py::test_docker
- [x] Checks ports — Evidence: `make doctor` output in comment
## How it was tested
make test
## Docs touched
README.md
## RAM impact
None
"""

ISSUE = {"number": 7, "body": "## Acceptance criteria\n- [ ] Checks Docker\n- [ ] Checks ports\n"}


def make_pr(**over):
    pr = {
        "number": 9,
        "state": "OPEN",
        "isDraft": False,
        "title": "feat(doctor): add make doctor",
        "body": BODY,
        "headRefName": "feature/make-doctor",
        "headRefOid": HEAD,
        "baseRefName": "main",
        "labels": [{"name": "qa:approved"}],
        "comments": [{"authorAssociation": "COLLABORATOR", "body": f"QA-Verdict: APPROVED\nQA-Commit: {HEAD}\n"}],
        "commits": [
            {"oid": HEAD, "messageHeadline": "feat(doctor): add make doctor", "messageBody": "Agent: platform-engineer"}
        ],
        "statusCheckRollup": [
            {"__typename": "CheckRun", "name": "conventions", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"__typename": "CheckRun", "name": "lint-test", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"__typename": "CheckRun", "name": "budget-smoke", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ],
    }
    pr.update(over)
    return pr


def run(pr=None, threads=(), blockers=(), issues=(ISSUE,), behind=0):
    return {r.name: r for r in p.evaluate(pr or make_pr(), list(threads), list(blockers), list(issues), behind)}


def failing(results):
    return sorted(n for n, r in results.items() if not r.ok)


def test_happy_path_is_ready():
    assert failing(run()) == []


def test_push_after_approval_invalidates_qa():
    results = run(make_pr(headRefOid=OLD))
    assert failing(results) == ["QA APPROVED on latest commit SHA"]
    assert "stale" in results["QA APPROVED on latest commit SHA"].detail


def test_qa_changes_requested_fails():
    pr = make_pr(
        comments=[{"authorAssociation": "COLLABORATOR", "body": f"QA-Verdict: CHANGES_REQUESTED\nQA-Commit: {HEAD}"}]
    )
    assert "QA APPROVED on latest commit SHA" in failing(run(pr))


def test_latest_qa_verdict_wins():
    comments = [
        {"authorAssociation": "COLLABORATOR", "body": f"QA-Verdict: APPROVED\nQA-Commit: {HEAD}"},
        {"authorAssociation": "COLLABORATOR", "body": f"QA-Verdict: CHANGES_REQUESTED\nQA-Commit: {HEAD}"},
    ]
    assert "QA APPROVED on latest commit SHA" in failing(run(make_pr(comments=comments)))


def test_missing_label_fails():
    assert "QA APPROVED on latest commit SHA" in failing(run(make_pr(labels=[])))


def test_ci_pending_or_missing_fails():
    pending = [{"__typename": "CheckRun", "name": "lint-test", "status": "IN_PROGRESS", "conclusion": ""}]
    assert "CI green on latest commit" in failing(run(make_pr(statusCheckRollup=pending)))


def test_missing_budget_smoke_job_fails_the_gate():
    assert "budget-smoke" in p.REQUIRED_CHECKS
    rollup = [c for c in make_pr()["statusCheckRollup"] if c["name"] != "budget-smoke"]
    results = run(make_pr(statusCheckRollup=rollup))
    assert failing(results) == ["CI green on latest commit"]
    assert "budget-smoke" in results["CI green on latest commit"].detail


def test_skipped_budget_smoke_fails_the_gate():
    rollup = [
        {**c, "conclusion": "SKIPPED"} if c["name"] == "budget-smoke" else c for c in make_pr()["statusCheckRollup"]
    ]
    assert "CI green on latest commit" in failing(run(make_pr(statusCheckRollup=rollup)))


def test_behind_base_fails():
    assert failing(run(behind=2)) == ["branch up to date with base"]


def test_unresolved_thread_and_blocker_fail():
    results = run(threads=[{"isResolved": False}], blockers=[{"number": 3, "body": "blocks #9"}])
    assert failing(results) == ["no open blocker issues linked", "no unresolved review threads"]


def test_unrelated_blocker_ignored():
    assert failing(run(blockers=[{"number": 3, "body": "blocks #19"}])) == []


def test_unticked_or_evidence_free_criteria_fail():
    body = BODY.replace("- [x] Checks Docker", "- [ ] Checks Docker")
    assert "acceptance criteria ticked with evidence" in failing(run(make_pr(body=body)))
    body = BODY.replace(" — Evidence: tests/unit/test_doctor.py::test_docker", "")
    assert "acceptance criteria ticked with evidence" in failing(run(make_pr(body=body)))


def test_no_linked_issue_fails():
    assert "acceptance criteria ticked with evidence" in failing(run(issues=[]))


def test_docs_na_needs_justification():
    assert failing(run(make_pr(body=BODY.replace("README.md", "N/A"))))  # bare N/A rejected
    ok = BODY.replace("README.md", "N/A: internal refactor, no user-facing change")
    assert failing(run(make_pr(body=ok))) == []


def test_template_comments_do_not_count_as_content():
    body = BODY.replace("None", "<!-- fill me in -->")
    assert "PR template complete" in failing(run(make_pr(body=body)))


def test_bad_branch_title_or_missing_trailer_fail():
    assert "Conventional Commits/Branch + Agent trailer" in failing(run(make_pr(headRefName="agent/qa/1")))
    commits = [{"oid": HEAD, "messageHeadline": "feat: x", "messageBody": ""}]
    assert "Conventional Commits/Branch + Agent trailer" in failing(run(make_pr(commits=commits)))


def test_draft_or_closed_fails():
    assert "PR is open and not a draft" in failing(run(make_pr(isDraft=True)))


def _forged(assoc, verdict="APPROVED"):
    return {"authorAssociation": assoc, "body": f"QA-Verdict: {verdict}\nQA-Commit: {HEAD}"}


def test_forged_verdict_from_untrusted_association_is_ignored():
    for assoc in ("NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "MANNEQUIN", None):
        pr = make_pr(comments=[_forged(assoc)])
        results = run(pr)
        assert failing(results) == ["QA APPROVED on latest commit SHA"], assoc
        assert "no QA verdict" in results["QA APPROVED on latest commit SHA"].detail


def test_untrusted_comment_cannot_override_trusted_verdict():
    for trusted in ("OWNER", "MEMBER", "COLLABORATOR"):
        comments = [_forged(trusted), _forged("NONE", "CHANGES_REQUESTED")]
        assert failing(run(make_pr(comments=comments))) == [], trusted


def test_trusted_associations_constant():
    assert p.TRUSTED_ASSOCIATIONS == {"OWNER", "MEMBER", "COLLABORATOR"}


def _run(name, conclusion, started, status="COMPLETED"):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion, "startedAt": started}


def test_required_check_skipped_or_neutral_is_not_passing():
    for concl in ("SKIPPED", "NEUTRAL"):
        roll = [
            _run("conventions", "SUCCESS", "t1"),
            _run("budget-smoke", "SUCCESS", "t1"),
            _run("lint-test", concl, "t1"),
        ]
        assert failing(run(make_pr(statusCheckRollup=roll))) == ["CI green on latest commit"], concl


def test_optional_check_skipped_is_fine():
    roll = make_pr()["statusCheckRollup"] + [_run("extra", "SKIPPED", "t1")]
    assert failing(run(make_pr(statusCheckRollup=roll))) == []


def test_duplicate_runs_latest_wins_regardless_of_order():
    ok, cancelled = (
        _run("lint-test", "SUCCESS", "2026-01-01T10:00:00Z"),
        _run("lint-test", "CANCELLED", "2026-01-01T11:00:00Z"),
    )
    base = [_run(n, "SUCCESS", "2026-01-01T10:00:00Z") for n in ("conventions", "budget-smoke")]
    # newer cancelled run hides an older success, in either list order
    assert "CI green on latest commit" in failing(run(make_pr(statusCheckRollup=base + [ok, cancelled])))
    assert "CI green on latest commit" in failing(run(make_pr(statusCheckRollup=base + [cancelled, ok])))
    # newer success supersedes an older cancelled run, in either list order
    old_cancel = _run("lint-test", "CANCELLED", "2026-01-01T09:00:00Z")
    assert failing(run(make_pr(statusCheckRollup=base + [old_cancel, ok]))) == []
    assert failing(run(make_pr(statusCheckRollup=base + [ok, old_cancel]))) == []


def test_run_without_started_at_counts_as_newest():
    old_ok = _run("lint-test", "SUCCESS", "2026-01-01T10:00:00Z")
    queued = {"__typename": "CheckRun", "name": "lint-test", "status": "QUEUED", "conclusion": None}
    base = [_run(n, "SUCCESS", "2026-01-01T10:00:00Z") for n in ("conventions", "budget-smoke")]
    for order in ([old_ok, queued], [queued, old_ok]):
        assert "CI green on latest commit" in failing(run(make_pr(statusCheckRollup=base + order)))


def test_incomplete_required_run_is_pending():
    roll = [_run("conventions", "SUCCESS", "t1"), _run("lint-test", None, "t2", status="IN_PROGRESS")]
    r = run(make_pr(statusCheckRollup=roll))["CI green on latest commit"]
    assert not r.ok and "pending" in r.detail
