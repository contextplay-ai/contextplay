"""Check shared component edits on a temporary PostgreSQL service."""

from __future__ import annotations

import json
import logging
import os

from playwright.sync_api import Page, expect, sync_playwright

from platform_browser import click, navigate, submit
from team_browser import connect


def inspect(page: Page, component: str) -> None:
    """Open the selected branch's exact component source."""
    navigate(page, "Versions")
    click(page, "component", component)
    expect(page.locator("#component-edit")).to_be_visible(timeout=12000)


def check(page: Page) -> None:
    """Exercise authenticated preview, save, reload and downgrade."""
    env = os.environ
    component = env["CONTEXTPLAY_COMPONENT_ID"]
    workflow = env["CONTEXTPLAY_COMPONENT_WORKFLOW"]
    version = env["CONTEXTPLAY_COMPONENT_VERSION"]
    revision = env["CONTEXTPLAY_COMPONENT_REVISION"]
    before = env["CONTEXTPLAY_COMPONENT_SOURCE"]
    after = "Keep the title to five words."
    page.goto(env["CONTEXTPLAY_COMPONENT_URL"] + "/?workflow=" + workflow)
    connect(page, env["CONTEXTPLAY_COMPONENT_TOKEN"])
    expect(page.locator("#workflow-picker")).to_have_value(workflow)
    inspect(page, component)
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text(revision[:10])
    expect(dialog).to_contain_text("Generation 2")
    expect(dialog).not_to_contain_text("beta")
    expect(page.locator("#component-edit")).to_have_value(before)
    page.locator("#component-edit").fill(after)
    with page.expect_response(lambda r: r.url.endswith("/component-revisions")) as preview:
        dialog.get_by_role("button", name="Preview changes").click()
    reviewed = preview.value.json()
    assert preview.value.ok and reviewed["generation"] == 2
    expect(dialog).to_contain_text(after)
    with page.expect_response(lambda r: r.url.endswith("/component-revisions")) as saved:
        submit(page, "Save revision")
    body = saved.value.request.post_data_json
    assert body["expected_generation"] == 2 and body["expected_revision"] == revision
    assert body["expected_preview"] == reviewed["preview_digest"] and not body["preview"]
    assert json.loads(body["replacement_json"]) == after
    result = saved.value.json()
    assert saved.value.ok and result["generation"] == 3 and result["version"]["parent_version"] == version
    expect(page.locator("#dimension-value")).to_have_value(after)
    inspect(page, component)
    expect(page.locator("#component-edit")).to_have_value(after)
    dialog.get_by_role("button", name="Cancel").click()
    connect(page, env["CONTEXTPLAY_COMPONENT_VIEWER_TOKEN"])
    expect(page.get_by_text("Workflow details unavailable")).to_be_visible()
    expect(page.get_by_role("link", name="Versions")).to_have_count(0)
    assert after not in page.content() and before not in page.content()
    assert not page.evaluate("localStorage.length || sessionStorage.length")
    logging.info("Team component editor passed generation 2 to 3, private source and metadata downgrade")


def main() -> None:
    """Run the team check in an isolated browser."""
    with sync_playwright() as driver:
        browser = driver.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            check(page)
            assert not errors, errors
        finally:
            browser.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
