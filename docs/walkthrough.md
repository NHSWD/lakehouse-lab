# Walkthrough

A terminal recording and screenshots of the running lakehouse. All data is synthetic, including the personal data. Both are
produced by scripts, so they can be taken again after a change.

## Terminal recording

[`walkthrough/demo.cast`](walkthrough/demo.cast) is an [asciinema](https://asciinema.org) recording. GitHub does not play it
in the page, so play it from a clone, with idle time capped at two seconds:

```sh
brew install asciinema
asciinema play docs/walkthrough/demo.cast
```

It shows three commands:

1. `make up PROFILES=etl,bi,ai,obs` (core and governance are always included). It was recorded against a cluster that
   already had these profiles and data, so it shows an update, not a first install.
2. `make smoke PROFILES=etl,bi,ai,obs`.
3. The demo, `tests/e2e/walkthrough_demo.py`: one Trino query run as five personas.

## One table, five personas

Trino decides what each persona gets back from the same table: the data engineer sees the raw values, analysts see them
masked, the regional analyst only the customers of its region, the data scientist hashes on gold, and the auditor nothing.
Trino's web UI does not show result rows, so this picture is a page rendered from the query results.

![The same query in Trino with raw, masked, row-filtered, hashed and denied results](walkthrough/trino-mask.png)

## Superset

The sales dashboard after a Keycloak login. The queries run as the signed-in persona, so the regional analyst's figures cover
its region only. The auditor has no dashboard.

Data engineer:

![Sales dashboard as data engineer](walkthrough/superset-data-engineer.png)

Analyst:

![Sales dashboard as analyst](walkthrough/superset-analyst.png)

Regional analyst:

![Sales dashboard as regional analyst, one region only](walkthrough/superset-regional-analyst.png)

Data scientist:

![Sales dashboard as data scientist](walkthrough/superset-data-scientist.png)

Business user:

![Sales dashboard as business user](walkthrough/superset-business-user.png)

## Chat

The same question, answered within the asker's permissions, with the Cube query that produced the answer. The model is a
local one in Ollama, so its wording differs from run to run.

Analyst:

![Chat answer for the analyst](walkthrough/chat-analyst.png)

Regional analyst:

![Chat answer for the regional analyst](walkthrough/chat-regional-analyst.png)

## Lineage in OpenMetadata

From the landing data through bronze, silver and gold to the Sales dashboard, around `gold.fct_order_items`:

![Lineage from landing to the Sales dashboard](walkthrough/openmetadata-lineage.png)

## Grafana

![Container dashboard in Grafana](walkthrough/grafana-containers.png)

## Take them again

You need all six profiles with data loaded ([operations runbook](runbooks/operations.md)), Ollama with both models, the
catalog metadata (`make metadata-ingest`), asciinema, and no running `make forward`. Run from the checkout that installed the
cluster, or follow the worktree rules of `.claude/skills/live-verify/SKILL.md`.

```sh
uv run python -m tests.e2e.walkthrough_cast                            # docs/walkthrough/demo.cast
uv run --group e2e playwright install chromium
uv run --group e2e python -m tests.e2e.walkthrough_screens             # docs/walkthrough/*.png
```

No password or token is meant to reach either. Each line of the recording is redacted before asciinema sees it and the
finished cast is scanned for the values in `.env`; the screenshot script takes no picture of a login form and stops if a
page's text holds one of those values. Look at the pictures before committing them all the same.
