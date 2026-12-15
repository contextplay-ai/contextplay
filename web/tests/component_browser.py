"""Exercise component changes through the public workbench on a disposable service."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, Page, Route, expect, sync_playwright

from platform_browser import click, navigate, run, submit

STYLE = "headline-style"
URL = os.environ["CONTEXTPLAY_WEB_URL"]
BASE = URL + "/v1/projects/studio/platform/workflows/"


def inspect(page: Page, component: str = STYLE) -> None:
    """Inspect one mapped component and require its exact source."""
    with page.expect_response(lambda r: "/component-sources/" in r.url) as source:
        click(page, "component", component)
    assert source.value.ok and "no-store" in source.value.headers["cache-control"]
    expect(page.locator("#component-edit")).to_be_visible()


def capture(page: Page, name: str) -> None:
    """Optionally retain local synthetic screenshots for layout inspection."""
    if os.environ.get("CONTEXTPLAY_CAPTURE"):
        target = Path("output/playwright") / f"component-{name}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=target)


def fits(page: Page) -> None:
    """Check the active review and page at narrow widths."""
    assert page.evaluate("""document.documentElement.scrollWidth <= innerWidth &&
        Array.from(document.querySelectorAll('dialog[open], dialog[open] .card-body'))
          .every(e => e.scrollWidth <= e.clientWidth + 1)""")


def register(page: Page, extra: bool) -> str:
    """Register one explicit example. Reject ambiguous manifest edits first."""
    page.goto(URL)
    navigate(page, "Versions")
    click(page, "component-example")
    field = page.locator("#workflow-manifest")
    document = json.loads(field.input_value())
    if extra:
        for value, message in [(r'{"id":"x","\u0069d":"y"}', "duplicate object key"),
                               ('{"id":"x","n":9007199254740993}', "safe integer")]:
            field.fill(value)
            page.get_by_role("button", name="Register workflow").click()
            expect(page.locator("#dialog-error")).to_contain_text(message)
        upload = page.locator("#workflow-file")
        register_button = page.get_by_role("button", name="Register workflow")
        upload.set_input_files({"name":"bad.json","mimeType":"application/json","buffer":b'{"id":"x","id":"y"}'})
        expect(page.locator("#dialog-error")).to_contain_text("duplicate object key")
        expect(field).to_have_value("")
        expect(register_button).to_be_disabled()
        document["fragments"]["window"] = {"max_tokens": 16000}
        document["component_ids"]["window"] = "title-window"
        document["agents"][0]["calls"][0]["context"]["context_window"] = {"$include": "window"}
        upload.set_input_files({"name":"sample.json","mimeType":"application/json",
                                "buffer":json.dumps(document).encode()})
        expect(field).to_have_value(json.dumps(document))
        expect(register_button).to_be_enabled()
    submit(page, "Register workflow")
    expect(page.locator("#workflow-picker")).to_have_value(document["id"], timeout=15000)
    return document["id"]


def review(page: Page, text: str) -> dict[str, Any]:
    """Inspect the actual reviewed diff and its request body."""
    field = page.locator("#component-edit")
    field.fill(text)
    with page.expect_response(lambda r: r.url.endswith("/component-revisions")) as response:
        page.get_by_role("button", name="Preview changes").click()
    assert response.value.ok, response.value.status
    assert response.value.request.post_data_json["preview"] is True
    expect(page.get_by_role("heading", name="Review component revision")).to_be_visible()
    report = response.value.json()
    assert json.loads(report["changes_json"]) == report["changes"]
    return report


def negative_checks(page: Page, workflow: str) -> None:
    """Close a pending request, switch components and race a second editor."""
    pending: list[Route] = []
    pattern = "**/component-sources/**/" + STYLE
    page.route(pattern, lambda route: pending.append(route))
    with page.expect_request(lambda r: "/component-sources/" in r.url):
        click(page, "component", STYLE)
    page.get_by_role("button", name="Close dialog").click()
    inspect(page, "title-window")
    assert len(pending) == 1
    pending.pop().continue_()
    page.unroute(pattern)
    field = page.locator("#component-edit")
    expect(field).to_have_value('{"max_tokens":16000}')
    for bad in ['{"max_tokens":9007199254740993}', '{"max_tokens":1,"max_tokens":17000}']:
        field.fill(bad)
        page.get_by_role("button", name="Preview changes").click()
        expect(page.locator("#dialog-error")).to_be_visible()
        expect(field).to_have_value(bad)
    review(page, '{"max_tokens":17000}')
    submit(page, "Save revision")
    expect(page.locator("#dimension-title")).to_have_text("Context window")
    navigate(page, "Versions")
    inspect(page)
    review(page, "Stale draft.")
    other = page.context.new_page()
    other.goto(URL + "/?workflow=" + workflow)
    navigate(other, "Versions")
    inspect(other)
    review(other, "A concurrent edit.")
    submit(other, "Save revision")
    other.close()
    page.get_by_role("button", name="Save revision").click()
    expect(page.get_by_role("dialog")).to_contain_text("STALE_GENERATION")
    assert "Stale draft." not in page.content()
    page.get_by_role("button", name="Close dialog").click()
    click(page, "reload")
    expect(page.locator(".component-panel")).to_contain_text("Generation 4")
    inspect(page)
    expect(field).to_have_value("A concurrent edit.")
    page.get_by_role("button", name="Cancel").click()


def exercise(browser: Browser, width: int) -> None:
    """Verify nested consumers, exact preview, isolated save and both scopes."""
    context = browser.new_context(viewport={"width":width,"height":940})
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    extensive = width == 1440
    try:
        workflow = register(page, extensive)
        navigate(page, "Versions")
        fits(page)
        inspect(page)
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text("voice → wrapper")
        expect(dialog).to_contain_text("writer/title")
        expect(page.locator("#component-edit")).to_have_value("Write a short title.")
        fits(page)
        capture(page, f"source-{width}")
        first = review(page, "Title for a new reader.")
        click_in_dialog = dialog.get_by_role("button", name="Edit again")
        click_in_dialog.click()
        expect(page.locator("#component-edit")).to_have_value("Title for a new reader.")
        update = "Use one line." if not extensive else "Use </textarea><b id='unsafe'>one line</b>."
        second = review(page, update)
        assert first["preview_digest"] != second["preview_digest"]
        expect(dialog.locator(".after pre")).to_have_text(update)
        expect(page.locator("#unsafe")).to_have_count(0)
        fits(page)
        capture(page, f"review-{width}")
        with page.expect_response(lambda r: r.url.endswith("/component-revisions")) as response:
            submit(page, "Save revision")
        body = response.value.request.post_data_json
        assert not body["preview"] and body["expected_preview"] == second["preview_digest"]
        assert json.loads(body["replacement_json"]) == update
        saved = response.value.json()
        assert saved["generation"] == 2
        expect(page.locator("#dimension-value")).to_have_value(update)
        for scope in (["workflow", "prompt"] if width == 768 else ["prompt","workflow"]):
            with page.expect_response(lambda r: r.url.endswith("/runs") and r.request.method == "POST") as executed:
                run(page, scope, 1)
            report = executed.value.json()
            assert report["candidate_version"] == saved["version"]["id"] and report["baseline"] is None
            assert report["candidate"]["calls"][0]["request"]["messages"][0]["content"] == update
        page.reload()
        expect(page.locator("#dimension-value")).to_have_value(update)
        navigate(page, "Versions")
        if extensive:
            negative_checks(page, workflow)
        assert page.request.get(BASE + workflow + "/environments").json()["items"] == []
        assert not errors, errors
        logging.info("%s %d · component preview, save, reopen and both scopes passed",browser.browser_type.name,width)
    finally:
        context.close()


def main() -> None:
    """Run against the isolated workbench started by scripts/test-web.sh."""
    with sync_playwright() as driver:
        for engine in [driver.chromium] + ([driver.webkit] if os.getenv("CONTEXTPLAY_WEBKIT") == "1" else []):
            browser = engine.launch()
            try:
                for width in [320,768,1440]:
                    exercise(browser,width)
            finally:
                browser.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
