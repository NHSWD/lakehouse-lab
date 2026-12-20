# Agent protocol

## Handoff (Staff Engineer -> agent)
Give the agent only: issue number, **worktree path**, **branch** (for rework, also the link to the QA verdict comment). It reads the issue (acceptance criteria, research note, owned paths) and
`docs/process/definition-of-done.md` itself; do not paste plans into the prompt. One task, one worktree, one branch.

## Result (agent -> Staff Engineer)
Keep the whole result to about 15 lines.
```
RESULT: DONE | BLOCKED
CHANGED: <files / PR url>
EVIDENCE: <command -> pass/fail; quote only failing lines, never full logs>
RISKS: <...>
QUESTION/OPTIONS/RECOMMENDATION: <only when BLOCKED: do not guess on cross-cutting matters>
```

## Output caps
Everything a command prints stays in your context for the rest of the task, so keep it small:
- Cap each command's output at about 100 lines.
- Search first, listing file and line only (`git grep -n <pattern> | cut -c1-120`, or `-l` for names), then read the one range you need.
- Do not chain several file dumps into one call, print whole large files, or re-read what you already have.

## Worktrees and branches
`git worktree add -b <type>/<description> ../lakehouse-lab-wt/<name> <base>`. Branch names follow ADR-0001. Agents commit with
`Agent: <role>` trailers, push only their own branch, and never `main`. **Pushes are not auto-approved**: `.claude/settings.json`
has no `git push` allow rule (a wildcard cannot be made safe against refspecs like `x:main`), so every push prompts and the refspec
is reviewed; pushes to `main`, refspec/`+`/force/delete pushes are denied outright.

## Stack lock
Only one agent uses the running Docker stack/ports at a time: `make stack-lock` before, `make stack-unlock` after (always, even on failure).
The lock lives in the git common dir (`<repo>/.git/stack-lock`), so it is shared by every worktree.

## The cluster and live runs
A new cluster downloads every image again, so reuse the one there is.
- Never run `make reset` or `minikube delete` on the `minikube` profile unless the executive approved it for this task. If a check needs fresh volumes (some demo steps do), return `BLOCKED` and ask.
- Run live only when the PR changes what happens in the cluster (charts, images, deployed config, cluster scripts, smoke or demo steps). Otherwise unit and render tests are the evidence.
- One live run per PR, on only the profiles it touches (`PROFILES=...`). The author runs it and records the command, head SHA and result in the PR. A later commit that changes cluster behaviour makes the record stale: run again.
- To pause between sessions use `minikube stop` / `minikube start`, which keep the releases; `make down` uninstalls them.

## Bookkeeping lives in GitHub, not in files
Status, the merge queue and decisions are derived from GitHub, so they never need a PR of their own:
- **Status**: one pinned issue labelled `status`, edited in place by the Staff Engineer.
- **Merge queue**: `gh pr list --label ready-for-merge`; the management summary is a PR comment.
- **Decisions**: issues labelled `decision` (template `.github/ISSUE_TEMPLATE/decision.md`: context, options,
  recommendation). The executive's answer is a closing comment.
- **History**: `git log`, `gh pr list --state all`, closed `decision` issues.
- **No authored pushes after QA approval.** A new authored commit changes the head SHA and invalidates the verdict (a merge of the base made by
  `scripts/update_pr.py` can carry the verdict over, see the QA verdict section). Anything that must be kept
  in a file (an ADR, a research note, docs) is written **before** QA reviews, so QA reviews exactly what merges.


QA verdict format, branch updates, conflict handling, gate and permission notes: `docs/process/qa-and-gate.md` (QA and Staff Engineer; dev agents read only its branch-update and conflict sections, when needed).
