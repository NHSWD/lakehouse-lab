"""Takes the screenshots of docs/walkthrough.md into docs/walkthrough/ (issue #319).

Needs all six profiles installed, the pipeline run, `make metadata-ingest`, Ollama, and no running `make forward`:
    uv run --group e2e playwright install chromium
    uv run --group e2e python -m tests.e2e.walkthrough_screens            # all
    uv run --group e2e python -m tests.e2e.walkthrough_screens grafana    # one group
Reads LAKEHOUSE_ENV_FILE (default: the repo-root .env). No picture is taken of a login form, and a page whose text holds
a secret fails the run.
"""

from __future__ import annotations

import argparse
import html
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

from governance import ingest
from scripts import gen_env
from tests.e2e import demo_m2, stack, walkthrough_demo, walkthrough_redact
from tests.e2e.test_chat_m5 import ANSWER_TIMEOUT, CHAT, QUESTION
from tests.e2e.test_chat_m5 import login as chat_login
from tests.e2e.test_superset_m4 import VIEWERS, keycloak_login, open_dashboard

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "docs" / "walkthrough"
ENV = gen_env.read_values(demo_m2.env_path().read_text())
SECRETS = walkthrough_redact.secret_values(ENV)
OPENMETADATA = f"http://localhost:{ENV['PORT_OPENMETADATA']}"
GRAFANA = f"http://localhost:{ENV['PORT_GRAFANA']}"
LINEAGE_TABLE = f"{ingest.TRINO_SERVICE}.lakehouse.gold.fct_order_items"
CHAT_PERSONAS = ("analyst", "regional_analyst")


def shot(page, name: str, clip: dict | None = None) -> None:
    shown = page.inner_text("body") + " ".join(i.input_value() for i in page.locator("input:visible").all())
    if page.locator("input[type=password]:visible").count() or walkthrough_redact.leaks(shown, SECRETS):
        raise SystemExit(f"{name}: the page shows a login form or a secret, no picture taken")
    OUT.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=OUT / f"{name}.png", animations="disabled", clip=clip)
    print(f"ok: docs/walkthrough/{name}.png", flush=True)


def keycloak_form(page, persona: str) -> None:
    page.fill("#username", persona)
    page.fill("#password", ENV[f"KEYCLOAK_PERSONA_PASSWORD_{persona.upper()}"])
    page.click("#kc-login")


def superset(new_page) -> None:
    for persona in VIEWERS:
        page = new_page(1440, 1340)
        keycloak_login(page, persona)
        open_dashboard(page, "sales", 6)
        # open_dashboard scrolled down to load every chart
        page.evaluate("[window, ...document.querySelectorAll('*')].forEach(e => e.scrollTo(0, 0))")
        page.wait_for_timeout(3000)  # the charts draw after their data arrived
        shot(page, f"superset-{persona.replace('_', '-')}")


def chat(new_page) -> None:
    for persona in CHAT_PERSONAS:
        page = new_page(1000, 1300)
        chat_login(page, persona)
        page.get_by_text(f"persona: {persona}").wait_for(timeout=60_000)
        page.get_by_test_id("stChatInputTextArea").fill(QUESTION)
        page.keyboard.press("Enter")
        page.get_by_text(f"Persona: {persona}").wait_for(timeout=ANSWER_TIMEOUT)
        page.get_by_test_id("stCode").first.wait_for(timeout=30_000)
        page.wait_for_timeout(1000)
        assert page.url.startswith(CHAT)
        shot(page, f"chat-{persona.replace('_', '-')}")


def openmetadata(new_page) -> None:
    page = new_page(1600, 900, scale=3)
    page.goto(OPENMETADATA)
    button = page.get_by_role("button", name=re.compile("Keycloak", re.I))
    button.or_(page.locator("#username")).first.wait_for(timeout=60_000)
    if button.count():
        button.click()
    keycloak_form(page, "data_engineer")
    page.wait_for_url(re.compile(re.escape(OPENMETADATA) + r"/(?!callback|signin).*"), timeout=60_000)
    page.wait_for_timeout(3000)
    page.goto(f"{OPENMETADATA}/table/{LINEAGE_TABLE}/lineage?fullscreen=true")
    page.locator('[data-testid^="lineage-node-"]').nth(1).wait_for(timeout=90_000)
    more = page.get_by_text("Load More", exact=True)
    for _ in range(12):  # the landing containers are one level above what the page loads at first
        page.wait_for_timeout(3000)
        if not more.count():
            break
        more.first.click()
    page.wait_for_timeout(3000)
    page.get_by_test_id("fit-screen").click()
    page.wait_for_timeout(3000)  # the graph is laid out after its nodes arrived
    # the graph is wide and flat: cut the picture to its nodes, at a scale that keeps their names readable
    boxes = [n.bounding_box() for n in page.locator('[data-testid^="lineage-node-"]').all()]
    left, top = min(b["x"] for b in boxes) - 20, min(b["y"] for b in boxes) - 30
    right = max(b["x"] + b["width"] for b in boxes) + 20
    bottom = max(b["y"] + b["height"] for b in boxes) + 30
    shot(page, "openmetadata-lineage", {"x": left, "y": top, "width": right - left, "height": bottom - top})


def grafana(new_page) -> None:
    page = new_page(1600, 1000)
    page.goto(f"{GRAFANA}/login")  # goes to Keycloak by itself
    keycloak_form(page, "data_engineer")
    page.wait_for_url(re.compile(re.escape(GRAFANA) + r"/(?!login).*"))
    page.goto(f"{GRAFANA}/d/containers?kiosk&from=now-1h&to=now")
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(5000)
    shot(page, "grafana-containers")


def mask_html(rows: list[dict]) -> str:
    """The query results as a page: Trino's own web UI shows queries, not their rows."""
    parts = [
        "<style>body{font:15px system-ui;margin:24px}table{border-collapse:collapse;margin:6px 0 4px}"
        "td,th{border:1px solid #bbb;padding:3px 10px;text-align:left}code{color:#555}.no{color:#b00020}</style>",
        "<h2>One table in Trino, five personas</h2>",
    ]
    for row in rows:
        parts.append(f"<h3>{html.escape(row['persona'])}</h3><code>{html.escape(row['sql'])}</code>")
        if row["error"]:
            parts.append(f"<p class=no>{html.escape(row['error'])}</p>")
            continue
        head = "".join(f"<th>{html.escape(c)}</th>" for c in row["columns"])
        body = "".join(
            "<tr>" + "".join(f"<td>{html.escape(v)}</td>" for v in values) + "</tr>" for values in row["rows"]
        )
        parts.append(f"<table><tr>{head}</tr>{body}</table>")
        if row["customers"] is not None:
            parts.append(f"<div>customers visible: {row['customers']}</div>")
    return "".join(parts)


def trino(new_page) -> None:
    page = new_page(1000, 1020)
    page.set_content(mask_html(walkthrough_demo.results()))
    shot(page, "trino-mask")


GROUPS = {"superset": superset, "chat": chat, "openmetadata": openmetadata, "grafana": grafana, "trino": trino}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Take the walkthrough's screenshots.")
    p.add_argument("groups", nargs="*", help=f"default: all of {', '.join(GROUPS)}")
    groups = p.parse_args(argv).groups or list(GROUPS)
    if unknown := set(groups) - set(GROUPS):
        p.error(f"unknown group(s) {sorted(unknown)}")
    with stack.forwarded(["core", "governance", "bi", "ai", "obs"]), sync_playwright() as pw:
        browser = pw.chromium.launch()

        def new_page(width: int, height: int, scale: int = 1):
            # a context per page: no persona inherits another's session
            size = {"width": width, "height": height}
            return browser.new_context(viewport=size, device_scale_factor=scale).new_page()

        for group in groups:
            GROUPS[group](new_page)
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
