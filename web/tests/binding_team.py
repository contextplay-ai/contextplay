"""Exercise public binding proposals with independent accounts on a disposable team."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
import time

from playwright.sync_api import Browser, Page, expect, sync_playwright

from platform_browser import click, navigate, open_panel
from team_browser import connect


def open_directory(browser: Browser, actor: str, width: int) -> Page:
    """Connect with one per-tab account and inspect its workflow directory."""
    page = browser.new_page(viewport={"width": width, "height": 900})
    page.set_default_timeout(6500)
    page.goto(os.environ["CONTEXTPLAY_WEB_URL"] + "/?workflow=second")
    page.wait_for_selector('[data-action="connect"]',state="attached")
    if not page.locator('[data-action="connect"]').first.is_visible():
        page.get_by_role("button", name="Toggle navigation").click()
    connect(page, os.environ[actor + "_TOKEN"])
    page.locator("#workflow-picker").select_option("second")
    expect(page.locator("#workflow-picker")).to_have_value("second")
    navigate(page, "Versions")
    expect(page.locator("#binding-generation")).to_have_text("1")
    expect(page.locator("#binding-names")).to_contain_text("source_review/review")
    return page


def check_width(page: Page) -> None:
    """Check the active form and directory at phone, tablet and desktop widths."""
    for width in (320, 768, 1440):
        page.set_viewport_size({"width": width, "height": 900})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), width
        assert page.locator("#binding-directory").evaluate("node => node.scrollWidth <= node.clientWidth"), width


def check(browser: Browser, name: str, approve: bool) -> None:
    """Review one proposal and verify its effect on the public directory."""
    page = open_directory(browser, "AUTHOR", 320)
    navigate(page, "Playground")
    click(page, "agent", "research")
    open_panel(page, "execution")
    page.locator("#prompt-binding").select_option("research/gather")
    with page.expect_response(lambda r: r.url.endswith("/plans") and r.request.method == "POST") as preview:
        click(page, "plan", "prompt")
    body = preview.value.request.post_data_json
    assert body["binding"] == "research/gather" and "target" not in body and "call" not in body
    assert preview.value.ok and preview.value.json()["binding_resolution"]["name"] == body["binding"]
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    navigate(page, "Versions")
    page.locator("#binding-rename summary").click()
    page.locator("#binding-old-name").select_option("source_review/review")
    page.locator("#binding-new-name").fill(name)
    start = int(time.time()) + 3600
    for field, when in (("activation", start), ("sunset", start + 600)):
        value = datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        page.locator("#binding-" + field).fill(value)
    reason = "Review this private schedule for " + name
    page.locator("#binding-reason").fill(reason)
    check_width(page)
    with page.expect_response(lambda r: r.url.endswith("/binding-renames") and r.request.method == "POST") as sent:
        page.get_by_role("button", name="Submit proposal").click()
    assert sent.value.ok, sent.value.status
    proposal = sent.value.json()
    assert proposal["activate_at"] == start and proposal["sunset_at"] == start + 600
    expect(page.locator("#binding-proposal-detail")).to_contain_text(reason)
    expect(page.locator("#binding-review-form")).to_have_count(0)
    connect(page, os.environ["VIEWER_TOKEN"])
    expect(page.get_by_text("Workflow details unavailable")).to_be_visible()
    assert reason not in page.content() and not page.evaluate("sessionStorage.length || localStorage.length")
    page.close()
    for actor, duty, width in (("OWNER", "binding_owner", 768), ("REVIEWER", "reviewer", 1440)):
        page = open_directory(browser, actor, width)
        expect(page.locator("#binding-rename-form")).to_have_count(0)
        click(page, "binding-inspect", proposal["id"])
        detail = page.locator("#binding-proposal-detail")
        expect(detail).to_contain_text(proposal["proposal_digest"])
        page.locator("#binding-duty").select_option(duty)
        check_width(page)
        decision = "Approve" if approve or actor == "OWNER" else "Reject"
        with page.expect_response(lambda r: r.url.endswith("/binding-decisions") and r.request.method == "POST") as vote:
            detail.get_by_role("button", name=decision, exact=True).click()
        assert vote.value.ok and vote.value.request.post_data_json["proposal_digest"] == proposal["proposal_digest"]
        if actor == "OWNER":
            expect(detail.get_by_role("button", name="Withdraw approval")).to_be_visible()
            if approve:
                page.route("**/binding-decisions", lambda route: route.fulfill(status=503, json={"code":"PLACEMENT_UNAVAILABLE"}))
                click(page, "binding-refresh")
            else:
                page.route("**/second/versions", lambda route: route.fulfill(status=401, json={"code":"ACCESS_REVOKED"}))
                click(page, "reload")
            expect(page.locator("#binding-proposal-detail")).to_have_count(0)
            assert reason not in page.content()
        elif approve:
            expect(page.locator("#binding-generation")).to_have_text("2")
            expect(page.locator("#binding-names")).to_contain_text(name)
        else:
            expect(page.locator("#binding-proposals")).to_contain_text("Rejected")
            expect(page.locator("#binding-names")).not_to_contain_text(name)
        page.close()


def main() -> None:
    """Run independent browser sessions against the real PostgreSQL service."""
    with sync_playwright() as driver:
        for engine, approve in ((driver.chromium, False), (driver.webkit, True)):
            browser = engine.launch()
            try:
                check(browser, "renamed-" + engine.name, approve)
                logging.info("%s binding controls passed at 320, 768 and 1440 px", engine.name)
            finally:
                browser.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
