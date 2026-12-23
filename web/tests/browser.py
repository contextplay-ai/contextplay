"""Exercise the Slides Studio workbench against a fresh local ContextPlay server."""

import argparse
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

from playwright.sync_api import Browser, Page, Route, expect, sync_playwright

from brand_browser import check_brand
from platform_browser import check as check_platform

WORKER_RESPONSE_TIMEOUT = 90_000


def click(page: Page, action: str) -> None:
    """Activate a workbench action by its stable DOM identifier."""
    page.locator(f'[data-action="{action}"]').click()


def execute(page: Page, action: str) -> dict[str, Any]:
    """Review and accept one replay execution plan."""
    result = page.locator("#run-result")
    previous = result.get_attribute("data-run") if result.count() else None
    click(page, action)
    expect(page.get_by_role("heading", name="Review execution plan")).to_be_visible()
    with page.expect_response(
        lambda response: response.url.endswith("/experiments") and response.request.method == "POST",
        timeout=WORKER_RESPONSE_TIMEOUT,
    ) as pending:
        page.get_by_role("button", name="Execute", exact=True).click()
    response = pending.value
    assert response.ok, response.text()
    expect(result).to_be_visible()
    if previous:
        expect(result).not_to_have_attribute("data-run", previous)
    return response.json()


def select_route(page: Page, route: str, width: int) -> None:
    """Follow a sidebar link using the navigation available at this width."""
    if width <= 980:
        click(page, "menu")
    page.get_by_role("navigation", name="Workspace").get_by_role("link", name=route).click()


def assert_page_fits(page: Page, section: str) -> None:
    """Report the usable viewport and the widest boxes if the document scrolls sideways."""
    layout = page.evaluate("""() => {
        const root = document.documentElement;
        if (root.scrollWidth <= root.clientWidth) return null;
        const boxes = [...document.body.querySelectorAll('*')].flatMap((element) => {
            if (!element.getClientRects().length) return [];
            const rect = element.getBoundingClientRect();
            if (rect.right <= root.clientWidth && rect.left >= 0) return [];
            const selector = element.localName + (element.id ? '#' + element.id : '') +
                Array.from(element.classList, name => '.' + name).join('');
            return [{selector, left: Math.round(rect.left), right: Math.round(rect.right)}];
        }).sort((a, b) => b.right - a.right);
        return {viewport: window.innerWidth, usable: root.clientWidth, scroll: root.scrollWidth,
            boxes: boxes.slice(0, 10)};
    }""")
    assert layout is None, f"{page.context.browser.browser_type.name} {section}: {layout}"


def check_layout(page: Page, url: str, width: int) -> None:
    """Validate navigation, capture provenance and page width on one viewport."""
    page.set_viewport_size({"width": width, "height": 920})
    page.goto(url)
    expect(page.get_by_role("heading", name="Slides Studio")).to_be_visible()
    expect(page.locator("#title-preview").get_by_text("A practical introduction to keyboard shortcuts for beginners", exact=True)).to_be_visible()
    assert_page_fits(page, "Workbench")
    name = page.context.browser.browser_type.name
    if screenshots := os.environ.get("CONTEXTPLAY_SLIDES_SCREENSHOTS"):
        page.screenshot(path=str(Path(screenshots) / f"slides-recorded-{name}-{width}.png"), full_page=True)
    if width == 320:
        wider_header_text = page.add_style_tag(content="""
            .topbar .environment > .pill { font-size: 18px; }
            .topbar .environment > .pin code { font-size: 12px; }
        """)
        try:
            assert_page_fits(page, "Workbench with wider header text")
            expect(page.get_by_text("Synthetic data", exact=True)).to_be_visible()
            expect(page.locator(".topbar .pin")).to_be_visible()
        finally:
            wider_header_text.evaluate("(style) => style.remove()")
    expect(page.locator("#workflow-map")).not_to_have_attribute("open", "")
    expect(page.locator("#exact-context")).not_to_have_attribute("open", "")
    expect(page.get_by_role("button", name="Compare titles")).to_be_visible()
    expect(page.locator("#compare-toggle")).to_be_checked()
    expect(page.locator("#instruction")).to_have_value("Write a descriptive title.")
    click(page, "short-title")
    expect(page.locator("#instruction")).to_have_value("Write a short title.")
    click(page, "reset")
    expect(page.locator("#instruction")).to_have_value("Write a descriptive title.")
    expect(page.locator("#run-result")).to_have_count(0)
    page.locator("#workflow-map > summary").click()
    page.locator('[data-node="outline"]').click()
    expect(page.get_by_text("Output to Title")).to_be_visible()
    page.locator("#exact-context > summary").click()
    page.get_by_role("button", name="Entry input").click()
    expect(page.get_by_text("Workflow entry input")).to_be_visible()
    select_route(page, "Scenarios", width)
    expect(page.get_by_role("heading", name="Scenarios")).to_be_visible()
    assert_page_fits(page, "Scenarios")
    select_route(page, "Workbench", width)


def check_evaluation_form(page: Page) -> None:
    """Keep the evaluation controls apart, inside the page and wide enough for their text."""
    select_route(page, "Evaluations", page.viewport_size["width"])
    expect(page.get_by_label("Candidate")).to_be_visible()
    for width in (320, 375, 768, 900, 1000, 1024, 1100, 1200, 1280, 1366, 1440):
        page.set_viewport_size({"width": width, "height": 920})
        problems = page.evaluate("""() => {
            const controls = [...document.querySelectorAll('.form-grid select, .form-grid .check-row, .form-grid .button')];
            const boxes = controls.map(control => control.getBoundingClientRect());
            const overlaps = controls.flatMap((control, i) => controls.slice(i + 1).flatMap((other, j) => {
                const a = boxes[i], b = boxes[i + 1 + j];
                return a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom
                    ? [`${control.id || control.textContent.trim()} overlaps ${other.id || other.textContent.trim()}`] : [];
            }));
            const clipped = controls.flatMap((control, i) => {
                control.style.cssText = 'width: max-content; max-width: none; justify-self: start';
                const natural = control.getBoundingClientRect().width;
                control.style.cssText = '';
                return natural > boxes[i].width + 1 ? [`${control.id || control.textContent.trim()} is clipped`] : [];
            });
            return [...overlaps, ...clipped];
        }""")
        assert not problems, f"{page.context.browser.browser_type.name} Evaluations {width}: {problems}"
        assert_page_fits(page, f"Evaluations {width}")
    select_route(page, "Workbench", 1440)


def check_source_origins(page: Page, url: str) -> None:
    """Verify that captured reads identify origins and metadata implies no observations."""
    base = url.removesuffix("/slides.html").rstrip("/") + "/v1/projects/studio"

    def post(path: str, data: dict) -> dict:
        """Make a synthetic capture or replay through the live service."""
        response = page.request.post(
            base + path, data=data, headers={"Idempotency-Key": str(uuid4())},
        )
        assert response.ok, response.text()
        return response.json()

    direct = post("/experiments", {
        "scope": "prompt", "inputs": {"topic": "Page layout", "audience": "beginners"},
    })
    recorded = post("/experiments", {"scope": "call", "invocation_id": "demo-title"})
    omitted = post("/experiments", {
        "scope": "prompt", "inputs": {"topic": "Audience: Label placement", "audience": "beginners"},
        "include_audience": False,
    })
    metadata = f"browser-metadata-{uuid4()}"
    post("/events:batch", {"events": [{"id": metadata, "invocation": {
        "run_id": metadata, "path": "slides/title", "step": "title",
        "turn": 1, "attempt": 1, "status": "complete", "fidelity": "metadata",
    }}]})
    probe = page.context.new_page()
    probe.goto(url)
    expect(probe.get_by_role("heading", name="Slides Studio")).to_be_visible()
    probe.locator("#exact-context > summary").click()
    for result, label, origin in [
        (direct, "Direct input", "Direct test input"),
        (recorded, "Recorded input", "Recorded invocation input"),
    ]:
        probe.locator("#invocation").select_option(result["candidate"]["calls"][0]["id"])
        probe.get_by_role("button", name=label, exact=True).last.click()
        expect(probe.locator("#source-topic")).to_contain_text(origin)
        expect(probe.locator("#source-audience")).to_contain_text(origin)
        probe.get_by_role("button", name="Captured messages").click()
    probe.locator("#invocation").select_option(omitted["candidate"]["calls"][0]["id"])
    probe.get_by_role("button", name="Direct input", exact=True).click()
    expect(probe.locator("#source-topic .pill")).to_have_text("Sent")
    expect(probe.locator("#source-audience .pill")).to_have_text("Omitted")
    probe.get_by_role("button", name="Captured messages").click()
    probe.locator("#invocation").select_option(metadata)
    expect(probe.get_by_text("Request messages unavailable")).to_be_visible()
    probe.get_by_role("button", name="Source provenance").click()
    expect(probe.locator(".source-item .pill")).to_have_text(
        ["Unavailable", "Unavailable", "Unavailable"]
    )
    probe.close()


def check_routing(page: Page) -> None:
    """Verify a direct title prompt and a fresh workflow that skips the title."""
    click(page, "edit-inputs")
    click(page, "short-title")
    click(page, "workflow-inputs")
    page.locator("#compare-toggle").uncheck()
    page.locator("#input-topic").fill("Page layout")
    execute(page, "plan-prompt")
    expect(page.locator(".text-result")).to_contain_text("Page layout for beginners")
    page.get_by_text("Routing controls", exact=True).click()
    page.locator("#title-visits").fill("3")
    page.locator("#title-visits").press("Tab")
    page.locator("#target-visit").select_option("2")
    candidate = execute(page, "plan-workflow")["candidate"]
    assert candidate["target_visit"] == 2 and candidate["target_attempts"] == 1
    assert [call["targeted"] for call in candidate["calls"]] == [False, False, True, False]
    page.locator("#target-visit").select_option("4")
    assert execute(page, "plan-workflow")["candidate"]["target_attempts"] == 0
    expect(page.locator("#run-result")).to_contain_text("Target not reached")
    page.locator("#target-visit").select_option("0")
    page.locator("#title-visits").fill("1")
    page.locator("#title-visits").press("Tab")
    page.locator("#skip-title").check()
    execute(page, "plan-workflow")
    expect(page.locator(".text-result")).to_contain_text("The workflow did not reach the title step.")
    page.locator("#skip-title").uncheck()
    click(page, "recorded-inputs")


def check_late_response(page: Page) -> None:
    """Verify that a response arriving after a switch does not select a result."""
    held: list[Route] = []
    pattern = "**/v1/projects/studio/experiments"
    page.route(pattern, lambda route: held.append(route))
    click(page, "plan-prompt")
    page.get_by_role("button", name="Execute", exact=True).click()
    select_route(page, "Scenarios", 1440)
    expect(page.get_by_role("heading", name="Scenarios")).to_be_visible()
    assert held
    with page.expect_response(lambda response: response.url.endswith("/experiments")):
        held[0].continue_()
    page.unroute(pattern)
    select_route(page, "Workbench", 1440)
    expect(page.locator(".preview")).to_contain_text("Recorded")
    expect(page.locator("#run-result")).to_have_count(0)


def check_actions(page: Page) -> None:
    """Verify isolated and full runs, then evaluate and release a recipe."""
    page.locator("#compare-toggle").check()
    compared = execute(page, "plan-prompt")
    assert [compared[arm]["counts"]["model"] for arm in ("baseline", "candidate")] == [1, 1]
    expect(page.locator(".text-result")).to_have_count(2)
    expect(page.locator(".text-result").last).to_contain_text("Keyboard shortcuts for beginners")
    name = page.context.browser.browser_type.name
    if screenshots := os.environ.get("CONTEXTPLAY_SLIDES_SCREENSHOTS"):
        page.screenshot(path=str(Path(screenshots) / f"slides-compared-{name}.png"))
    expect(page.locator(".preview")).to_contain_text("Outline and layout were skipped")
    page.locator("#compare-toggle").check()
    execute(page, "plan-workflow")
    expect(page.locator(".preview")).to_contain_text("Single line", timeout=10000)
    expect(page.get_by_role("heading", name="Baseline replay")).to_be_visible()
    expect(page.locator(".outcome")).to_contain_text("First divergence")
    page.locator("#instruction").fill("Write a question.")
    expect(page.locator("#instruction")).to_have_value("Write a question.")
    expect(page.locator(".outcome")).to_contain_text("Inputs or draft changed")
    click(page, "short-title")
    click(page, "save-draft")
    expect(page.get_by_role("heading", name="Draft saved")).to_be_visible()
    page.get_by_role("button", name="Close", exact=True).click()
    page.locator("#instruction").fill("Write a question.")
    click(page, "load-draft")
    page.get_by_role("dialog").get_by_role("button", name="Open draft", exact=True).click()
    expect(page.locator("#instruction")).to_have_value("Write a short title.")
    select_route(page, "Versions", 1440)
    click(page, "create-version")
    expect(page.get_by_role("heading", name="Version created")).to_be_visible()
    page.get_by_role("button", name="Close", exact=True).click()
    select_route(page, "Evaluations", 1440)
    with page.expect_response(
        lambda response: response.url.endswith("/search") and response.request.method == "POST",
        timeout=WORKER_RESPONSE_TIMEOUT,
    ) as pending:
        click(page, "search")
    assert pending.value.ok, pending.value.text()
    expect(page.get_by_role("heading", name="Search results")).to_be_visible()
    expect(page.get_by_role("table").first).to_contain_text("Write a short title.")
    click(page, "evaluate")
    expect(page.get_by_text("3/3 passed", exact=True)).to_be_visible(timeout=WORKER_RESPONSE_TIMEOUT)
    select_route(page, "Versions", 1440)
    page.locator('[data-action="publish"]:enabled').first.click()
    expect(page.get_by_role("heading", name="Publish candidate")).to_be_visible()
    page.get_by_role("dialog").get_by_role("button", name="Publish", exact=True).click()
    expect(page.locator(".production")).to_contain_text("Write a short title.")
    click(page, "rollback")
    page.get_by_role("dialog").get_by_role("button", name="Roll back", exact=True).click()
    expect(page.locator(".production")).to_contain_text("Write a descriptive title.")
    expect(page.locator(".alert")).to_have_count(0)


def check_empty_history(page: Page, url: str, first_scope: str) -> None:
    """Use the same title edit from both independent inputs on a fresh service."""
    with page.expect_response(lambda response: response.url.endswith("/workspace")) as pending:
        page.goto(url)
    workspace = pending.value.json()
    assert workspace["invocation"] is None and workspace["invocations"] == []
    assert workspace["experiments"] == []
    expect(page.get_by_role("heading", name="Slides Studio")).to_be_visible()
    expect(page.get_by_role("button", name="Captured messages")).to_have_count(0)
    expect(page.get_by_role("button", name="Inspect call")).to_have_count(0)
    expect(page.get_by_text("No recorded title", exact=True)).to_be_visible()
    assert page.request.get(url.removesuffix("/slides.html") + "/v1/projects/studio/workspace").json()["experiments"] == []
    click(page, "workflow-inputs")
    page.locator("#input-topic" if first_scope == "prompt" else "#entry-brief").fill("")
    click(page, "plan-" + first_scope)
    if first_scope == "prompt":
        expect(page.get_by_role("alert")).to_contain_text("Enter a topic to test the title.")
        topic = page.get_by_role("textbox", name="Topic", exact=True)
        expect(topic).to_be_focused()
        expect(topic).to_have_attribute("aria-invalid", "true")
        expect(topic).to_have_accessible_description("Enter a topic to test the title.")
        width = page.viewport_size["width"]
        select_route(page, "Evaluations", width)
        expect(page.get_by_role("alert")).to_have_count(0)
        select_route(page, "Workbench", width)
        expect(topic).to_have_value("")
        expect(topic).not_to_have_attribute("aria-invalid", "true")
        click(page, "plan-prompt")
        expect(topic).to_be_focused()
        expect(topic).to_have_attribute("aria-invalid", "true")
        topic.fill("Page layout")
        expect(topic).not_to_have_attribute("aria-invalid", "true")
        expect(page.get_by_role("alert")).to_have_count(0)
    else:
        expect(page.get_by_role("alert")).to_contain_text("Expected nonempty text")
    expect(page.locator("#run-result")).to_have_count(0)
    page.locator("#input-topic").fill("Page layout")
    page.locator("#entry-brief").fill("Text styles: Use formats consistently")
    page.locator("#instruction").fill("Write a question.")
    page.locator("#compare-toggle").uncheck()
    scopes = (first_scope, "prompt" if first_scope == "workflow" else "workflow")
    for scope in scopes:
        result = execute(page, "plan-" + scope)
        assert result["plan"]["invocation_id"] is None and "baseline" not in result
        assert result["candidate"]["counts"]["tool"] == result["candidate"]["counts"]["write"] == 0
        expected_trace = ["title"] if scope == "prompt" else ["outline", "title", "layout"]
        expected_topic = "page layout" if scope == "prompt" else "text styles"
        assert result["candidate"]["trace"] == expected_trace
        assert result["candidate"]["counts"]["model"] == (1 if scope == "prompt" else 2)
        expect(page.locator(".preview")).to_contain_text(
            f"How do you use {expected_topic} for beginners?"
        )
        expect(page.locator("#instruction")).to_have_value("Write a question.")
        expect(page.locator("#title-preview-heading")).to_be_focused()
        expect(page.locator("#title-preview-heading")).to_be_in_viewport()
        click(page, "back-to-title")
        expect(page.locator("#title-editor-heading")).to_be_focused()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    current = page.request.get(url.removesuffix("/slides.html") + "/v1/projects/studio/workspace").json()
    assert current["channel"] == workspace["channel"] and current["audit"] == workspace["audit"]


def check_part_provenance(browser: Browser, url: str) -> None:
    """Show both provenance states, page metadata, and preserve older run cards."""
    page = browser.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    for width in (320, 768, 1440):
        page.set_viewport_size({"width": width, "height": 960})
        page.goto(url)
        expect(page.get_by_role("heading", name="What changes if I edit this prompt?", exact=True)).to_be_visible(timeout=15_000)
        page.evaluate("""async () => {
          const {callResults} = await import('/platform-results.js');
          const fixture = document.createElement('section');
          fixture.id = 'part-provenance-test';
          fixture.classList.add('card-body');
          const parts = Array.from({length:13}, (_,index) => ({
            dimension:'history', key:String(index), role:'user', part:0, offset:0,
            message:index === 12 ? null : index, selected:index !== 12,
            reason:index === 12 ? 'context_window' : 'included',
            revision:index === 12 ? 'synthetic-revision' : 'a'.repeat(64), transform:'identity',
            digest:'b'.repeat(64), estimated_tokens:43, content:'UNEXPECTED_PART_PAYLOAD',
          }));
          fixture.innerHTML = callResults({calls:[
            {id:'new',agent:'research',call:'new',status:'complete',provenance:{parts}},
            {id:'old',agent:'research',call:'old',status:'complete',provenance:{fidelity:'complete'}},
          ]},'candidate','new',false);
          document.body.append(fixture);
        }""")
        fixture = page.locator("#part-provenance-test")
        summary = fixture.get_by_text("Content part provenance", exact=True)
        expect(summary).to_have_count(1)
        summary.click()
        panel = fixture.locator(".part-evidence")
        expect(panel).to_contain_text("12 included · 1 dropped")
        expect(panel.locator(".part-record")).to_have_count(12)
        expect(panel.get_by_role("status")).to_have_text("1–12 of 13")
        panel.get_by_role("button", name="Next parts").click()
        expect(panel.locator(".part-record")).to_have_count(1)
        row = panel.locator(".part-record")
        for field in ("History", "Dropped", "Context Window", "synthetic-revision", "identity", "43", "b" * 64):
            expect(row).to_contain_text(field)
        expect(row.get_by_text("Message index", exact=True).locator("..")).to_contain_text("—")
        expect(panel.get_by_role("status")).to_have_text("13–13 of 13")
        assert "UNEXPECTED_PART_PAYLOAD" not in panel.inner_html()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        panel.get_by_role("button", name="Previous parts").click()
        expect(panel.get_by_role("status")).to_have_text("1–12 of 13")
    assert not errors, errors
    page.close()


def main() -> None:
    """Run the browser checks using Chromium and a clean local service."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--empty-history", nargs=2, metavar=("ENGINE", "FIRST_SCOPE"))
    parser.add_argument("--part-provenance", choices=("chromium", "webkit"))
    parser.add_argument("--slides-only", choices=("chromium", "webkit"))
    args = parser.parse_args()
    base = os.environ.get("CONTEXTPLAY_WEB_URL", "http://127.0.0.1:8417").rstrip("/")
    url = base + "/slides.html"
    with sync_playwright() as playwright:
        if args.part_provenance:
            browser = getattr(playwright, args.part_provenance).launch()
            check_part_provenance(browser, base)
            browser.close()
            return
        if args.empty_history:
            engine, first_scope = args.empty_history
            browser = getattr(playwright, engine).launch()
            check_empty_history(browser.new_page(viewport={"width":320,"height":920}), url, first_scope)
            browser.close()
            return
        browser = getattr(playwright, args.slides_only or "chromium").launch()
        page = browser.new_context().new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        for width in (320, 768, 1440):
            check_layout(page, url, width)
        check_evaluation_form(page)
        check_late_response(page)
        check_source_origins(page, url)
        check_routing(page)
        check_actions(page)
        assert not errors, errors
        if args.slides_only:
            return
        check_platform(browser, base)
        check_part_provenance(browser, base)
        check_brand(browser, base, pulses=True)
        if os.environ.get("CONTEXTPLAY_WEBKIT") == "1":
            webkit = playwright.webkit.launch()
            slides = webkit.new_page()
            for width in (320, 768, 1440):
                check_layout(slides, url, width)
            check_evaluation_form(slides)
            check_routing(slides)
            slides.close()
            check_platform(webkit, base, extensive=False)
            check_part_provenance(webkit, base)
            check_brand(webkit, base)


if __name__ == "__main__":
    main()
