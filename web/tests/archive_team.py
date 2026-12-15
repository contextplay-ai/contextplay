"""Exercise permanent binding archive with independent authenticated browser tabs."""

from __future__ import annotations

import logging
import os

from playwright.sync_api import Browser, expect, sync_playwright

from binding_team import check_width, open_directory
from platform_browser import click, navigate
from team_browser import connect


def check_archive(browser: Browser) -> None:
    """Archive one unused workflow binding through its two review seats."""
    author = open_directory(browser, "AUTHOR", 320)
    reason = "Retire the synthetic source review call."
    author.locator("#binding-archive summary").click()
    author.locator("#binding-archive-name").select_option("source_review/review")
    author.locator("#binding-archive-reason").fill(reason)
    check_width(author)
    with author.expect_response(
        lambda response: response.url.endswith("/binding-archives")
        and response.request.method == "POST"
    ) as submitted:
        author.get_by_role("button", name="Submit archive proposal").click()
    assert submitted.value.ok, submitted.value.status
    assert submitted.value.request.post_data_json == {
        "name": "source_review/review",
        "reason": reason,
        "expected_generation": 1,
    }
    proposal = submitted.value.json()
    assert proposal["operation"] == "archive"
    expect(author.locator("#binding-generation")).to_have_text("1")
    expect(author.locator("#binding-proposal-detail")).to_contain_text(reason)
    expect(author.locator("#binding-review-form")).to_have_count(0)

    for actor, duty, width in (("OWNER", "binding_owner", 768), ("REVIEWER", "reviewer", 1440)):
        page = open_directory(browser, actor, width)
        expect(page.locator("#binding-archive-form")).to_have_count(0)
        click(page, "binding-inspect", proposal["id"])
        detail = page.locator("#binding-proposal-detail")
        expect(detail).to_contain_text(proposal["proposal_digest"])
        expect(detail).to_contain_text(reason)
        page.locator("#binding-duty").select_option(duty)
        check_width(page)
        with page.expect_response(
            lambda response: response.url.endswith("/binding-decisions")
            and response.request.method == "POST"
        ) as voted:
            detail.get_by_role("button", name="Approve", exact=True).click()
        assert voted.value.ok, voted.value.status
        assert voted.value.request.post_data_json == {
            "proposal": proposal["id"],
            "proposal_digest": proposal["proposal_digest"],
            "duty": duty,
            "decision": "approve",
        }
        if actor == "OWNER":
            expect(page.locator("#binding-generation")).to_have_text("1")
            expect(detail.get_by_role("button", name="Withdraw approval")).to_be_visible()
        else:
            expect(page.locator("#binding-generation")).to_have_text("2")
            binding = page.locator("#binding-names .item-row").filter(
                has=page.get_by_role("heading", name="source_review/review", exact=True)
            )
            expect(binding.get_by_text("Archived", exact=True)).to_be_visible()
            expect(page.locator("#binding-review-form")).to_have_count(0)
            page.route(
                "**/second/binding-archives",
                lambda route: route.fulfill(status=503, json={"code": "PLACEMENT_UNAVAILABLE"}),
            )
            click(page, "binding-refresh")
            expect(detail).to_have_count(0)
            assert reason not in page.content()
        page.close()

    click(author, "binding-refresh")
    expect(author.locator("#binding-generation")).to_have_text("2")
    expect(author.locator('#binding-archive-name option[value="source_review/review"]')).to_have_count(0)
    expect(author.locator('#binding-old-name option[value="source_review/review"]')).to_have_count(0)
    navigate(author, "Playground")
    click(author, "agent", "source_review")
    expect(author.locator('#prompt-binding option[value="source_review/review"]')).to_have_count(0)
    with author.expect_response(
        lambda response: response.url.endswith("/plans") and response.request.method == "POST"
    ) as denied:
        click(author, "plan", "prompt")
    assert denied.value.status == 410 and denied.value.json()["code"] == "BINDING_ARCHIVED"

    connect(author, os.environ["VIEWER_TOKEN"])
    expect(author.get_by_text("Workflow details unavailable")).to_be_visible()
    assert reason not in author.content()
    assert not author.evaluate("sessionStorage.length || localStorage.length")
    author.close()


def main() -> None:
    """Run the archive flow against the disposable authenticated team."""
    with sync_playwright() as driver:
        browser = driver.chromium.launch()
        try:
            check_archive(browser)
            logging.info("Chromium binding archive controls passed at 320, 768 and 1440 px")
        finally:
            browser.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
