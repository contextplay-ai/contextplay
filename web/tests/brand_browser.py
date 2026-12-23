"""Verify brand and responsive navigation on both production workbench routes."""

from __future__ import annotations

import os
from pathlib import Path

from playwright.sync_api import Browser, Page, expect, sync_playwright

from platform_browser import click, navigate, open_panel, run, submit

ROOT = Path(__file__).resolve().parents[2]
ROUTES = {
    "/": [
        ("Playground", "playground"), ("Runs", "runs"), ("Datasets", "datasets"),
        ("Experiments", "experiments"), ("Versions", "versions"),
        ("Releases", "releases"), ("Operations", "operations"),
    ],
    "/slides.html": [
        ("Workbench", "workbench"), ("Scenarios", "scenarios"),
        ("Evaluations", "evaluations"), ("Versions", "versions"),
    ],
}


def check_routes(browser: Browser, origin: str, snapshots: Path | None) -> None:
    """Visit each navigation entry and verify the sidebar and page fit."""
    for width in (320, 768, 1440):
        for surface, routes in ROUTES.items():
            page = browser.new_page(viewport={"width": width, "height": 950})
            page.goto(origin + surface)
            main = page.locator("#workspace")
            expect(main).to_have_attribute("data-screen", routes[0][1])
            expect(main.locator("h1")).to_be_visible()
            assert page.locator("html").evaluate("(el) => getComputedStyle(el).backgroundColor") in {
                "rgba(0, 0, 0, 0)", "rgb(250, 249, 246)",
            }
            assert page.locator("html").evaluate("(el) => getComputedStyle(el).fontFamily.startsWith('Manrope')")
            assert main.locator("h1 em").evaluate("(el) => getComputedStyle(el).fontFamily.startsWith('Fraunces')")
            assert page.evaluate("""async () => {
                const families = ['760 14px Manrope', 'italic 500 28px Fraunces', '500 12px "IBM Plex Mono"'];
                const faces = await Promise.all(families.map(family => document.fonts.load(family)));
                return faces.every(fonts => fonts.some(font => font.status === 'loaded'));
            }""")
            assert page.locator(".sidebar .brand img").get_attribute("src") == "/mark.svg"
            if width < 900:
                menu = page.get_by_role("button", name="Toggle navigation")
                expect(page.locator(".mobile-mark")).to_be_visible()
                menu.click()
                expect(page.get_by_role("navigation", name="Workspace")).to_be_visible()
                assert page.locator(".nav-backdrop").evaluate(
                    "(backdrop) => getComputedStyle(backdrop).backgroundColor !== 'rgba(0, 0, 0, 0)'",
                )
                page.keyboard.press("Escape")
                expect(menu).to_be_focused()
                expect(menu).to_have_attribute("aria-expanded", "false")
            for index, (label, route) in enumerate(routes):
                if index:
                    navigate(page, label)
                    expect(main).to_have_attribute("data-screen", route)
                    if width < 900:
                        expect(page.get_by_role("navigation", name="Workspace")).not_to_be_visible()
                expect(main.locator("h1")).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (surface, route, width)
                if snapshots and (index == 0 or width == 1440):
                    name = "studio" if surface == "/slides.html" else "platform"
                    page.evaluate("window.scrollTo(0, 0)")
                    page.screenshot(path=snapshots / f"{browser.browser_type.name}-{name}-{route}-{width}.png",
                                    animations="disabled", full_page=True)
            page.close()


def check_guide_menu(browser: Browser) -> None:
    """Keep the brand guide's index menu on screen at the narrowest supported width."""
    page = browser.new_page(viewport={"width": 320, "height": 740})
    page.goto((ROOT / "website/brand.html").as_uri())
    page.locator(".index > summary").click()
    menu = page.locator(".index nav")
    expect(menu).to_be_visible()
    box = menu.bounding_box()
    assert box and box["x"] >= 0 and box["x"] + box["width"] <= 320, box
    page.close()


def check_mark(browser: Browser, origin: str) -> None:
    """Verify that the shared SVG animates only with a motion preference."""
    page = browser.new_page(reduced_motion="no-preference")
    page.goto(origin + "/mark.svg")
    layer = page.locator("svg .fold")
    expect(layer).to_have_css("animation-name", "replay")
    expect(layer).to_have_css("animation-duration", "0.42s")
    page.emulate_media(reduced_motion="reduce")
    expect(layer).to_have_css("animation-name", "none")
    page.close()


def listen_for_pulses(page: Page) -> None:
    """Record visible trace animations without replacing their normal behavior."""
    page.add_init_script("""(() => {
        window.tracePulses = [];
        const animate = Element.prototype.animate;
        Element.prototype.animate = function(frames, options) {
            if (this.matches('[data-graph-node], .flow-node')) {
                window.tracePulses.push([this.dataset.graphNode ?? this.dataset.node, options.duration]);
            }
            return animate.call(this, frames, options);
        };
    })()""")


def execute_slide(page: Page, scope: str) -> dict:
    """Execute a Slides preview and return the observed trace."""
    click(page, scope)
    with page.expect_response(lambda reply: reply.url.endswith("/experiments")
                              and reply.request.method == "POST", timeout=90_000) as captured:
        page.get_by_role("button", name="Execute", exact=True).click()
    assert captured.value.ok, captured.value.text()
    expect(page.locator("#run-result")).to_be_visible()
    return captured.value.json()


def check_pulses(browser: Browser, origin: str) -> None:
    """Tie both workbench animations to actual calls and respect reduced motion."""
    page = browser.new_page(viewport={"width": 1440, "height": 950})
    listen_for_pulses(page)
    page.goto(origin + "/")
    expect(page.locator("#workspace h1")).to_be_visible()
    assert page.evaluate("tracePulses") == []
    open_panel(page, "graph")
    run(page, "workflow", 8)
    pulses = page.evaluate("tracePulses")
    assert {node for node, _ in pulses} == {"research", "source_review", "analysis", "writing", "editing"}
    assert all(duration == 200 for _, duration in pulses)
    navigate(page, "Runs")
    navigate(page, "Playground")
    assert page.evaluate("tracePulses") == pulses

    page.goto(origin + "/slides.html")
    if page.locator("#workflow-map").count():
        page.locator("#workflow-map > summary").click()
    result = execute_slide(page, "plan-prompt")
    assert result["candidate"]["trace"] == ["title"]
    assert page.evaluate("tracePulses") == [["title", 200]]

    page.emulate_media(reduced_motion="reduce")
    page.reload()
    execute_slide(page, "plan-workflow")
    assert page.evaluate("tracePulses") == []
    page.close()


def check_first_comparison(browser: Browser, origin: str, snapshots: Path | None) -> None:
    """Complete a prompt comparison from the default mobile entry point."""
    page = browser.new_page(viewport={"width": 1280, "height": 720})
    page.goto(origin + "/")
    expect(page.get_by_role("heading", name="What changes if I edit this prompt?")).to_be_visible()
    expect(page.get_by_role("button", name="Compare prompts", exact=True)).to_be_in_viewport(ratio=1)
    if snapshots:
        page.screenshot(path=snapshots / "chromium-platform-first-view-1280.png", animations="disabled")
    page.set_viewport_size({"width": 320, "height": 950})
    expect(page.get_by_role("button", name="Compare prompts", exact=True)).to_be_in_viewport(ratio=1)
    expect(page.get_by_role("button", name="This call", exact=True)).to_have_attribute("aria-pressed", "true")
    expect(page.get_by_text("2 model calls · same input for both versions")).to_be_visible()
    expect(page.get_by_text("Uses synthetic upstream context.")).to_be_visible()
    for name in ("graph", "execution", "context"):
        assert not page.locator(f'[data-panel="{name}"]').evaluate("node => node.open")
    original = page.get_by_label("System prompt", exact=True).input_value()
    page.get_by_role("button", name="Compare prompts", exact=True).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("Both arms use the same version.")
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    page.get_by_role("button", name="Try an example edit", exact=True).click()
    edited = page.get_by_label("System prompt", exact=True).input_value()
    assert edited != original
    page.get_by_role("button", name="Undo example edit", exact=True).click()
    expect(page.get_by_label("System prompt", exact=True)).to_have_value(original)
    page.get_by_role("button", name="Try an example edit", exact=True).click()
    page.get_by_label("System prompt", exact=True).fill("A later manual prompt")
    expect(page.get_by_role("button", name="Undo example edit", exact=True)).to_have_count(0)
    page.get_by_role("button", name="Try an example edit", exact=True).click()
    page.get_by_role("button", name="Undo example edit", exact=True).click()
    expect(page.get_by_label("System prompt", exact=True)).to_have_value("A later manual prompt")
    page.get_by_role("button", name="Try an example edit", exact=True).click()
    open_panel(page, "context")
    page.get_by_role("button", name="Reset field", exact=True).click()
    expect(page.get_by_role("button", name="Undo example edit", exact=True)).to_have_count(0)
    expect(page.get_by_label("System prompt", exact=True)).to_have_value(original)
    page.get_by_role("button", name="Try an example edit", exact=True).click()
    page.get_by_role("textbox", name="Sample input", exact=True).fill("heat pumps")

    with page.expect_response(lambda reply: reply.url.endswith("/plans")
                              and reply.request.method == "POST") as captured:
        page.get_by_role("button", name="Compare prompts", exact=True).click()
    plan = captured.value.json()
    assert captured.value.ok, plan
    assert plan["scope"] == "prompt" and plan["estimated_calls"] == 2
    assert plan["input"] == {"query": "heat pumps"}
    assert plan["baseline"] and plan["baseline"] != plan["candidate"]
    submit(page, "Execute run")
    result = page.locator("#comparison-result")
    expect(result.get_by_role("heading", name="Before", exact=True)).to_be_visible()
    expect(result.get_by_role("heading", name="After", exact=True)).to_be_visible()
    expect(result.locator(".comparison-arm").first).to_contain_text(original)
    expect(result.locator(".comparison-arm").last).to_contain_text(edited)
    assert not result.locator('[data-panel="trace"]').evaluate("node => node.open")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    if snapshots:
        page.screenshot(path=snapshots / "chromium-platform-first-comparison-320.png",
                        animations="disabled", full_page=True)
    page.get_by_role("textbox", name="Sample input", exact=True).fill("grid storage")
    expect(result.get_by_text("Earlier comparison", exact=True)).to_be_visible()
    expect(result.get_by_role("button", name="Save current draft")).to_be_visible()
    with page.expect_response(lambda reply: reply.url.endswith("/plans")
                              and reply.request.method == "POST") as full:
        result.get_by_role("button", name="Test full workflow", exact=True).click()
    full_plan = full.value.json()
    assert full.value.ok, full_plan
    assert full_plan["scope"] == "workflow" and full_plan["estimated_calls"] == 16
    assert full_plan["baseline"] == plan["baseline"]
    submit(page, "Execute run")
    expect(result).to_contain_text("16 model calls")
    expect(result).to_contain_text("same starting input")
    expect(result.get_by_role("button", name="Test full workflow")).to_have_count(0)
    final_prompt = "Summarize the final evidence and limitations."
    page.get_by_label("System prompt", exact=True).fill(final_prompt)
    expect(result.get_by_text("Earlier comparison", exact=True)).to_be_visible()
    result.get_by_role("button", name="Save current draft", exact=True).click()
    page.get_by_label("Destination branch", exact=True).select_option("")
    with page.expect_request(lambda request: request.url.endswith("/versions")
                             and request.method == "POST") as saved:
        submit(page, "Save version")
    assert saved.value.post_data_json["context"]["analysis"]["analyze"]["system_prompt"] == final_prompt
    expect(page.locator("#draft-state")).to_have_text("Synced")

    open_panel(page, "execution")
    upstream = page.get_by_label("Scoped upstream input", exact=True)
    upstream.select_option("")
    expect(upstream).to_be_visible()
    upstream.select_option("sample")
    expect(upstream).to_be_visible()

    incomplete = page.evaluate("""async () => {
        const {guidedResult} = await import('/platform-results.js');
        const baseline = {status:'completed',output:'Before'};
        const candidate = {status:'failed',error:{code:'WORKER_ERROR',message:'Synthetic failure'}};
        const target = document.createElement('template');
        target.innerHTML = guidedResult({id:'incomplete',baseline,candidate,actual_calls:1}, 'analysis', 'analyze', false, false, 'workflow');
        return target.content.textContent;
    }""")
    assert "Comparison incomplete" in incomplete
    assert "both versions received" not in incomplete and "model calls" not in incomplete
    page.close()


def check_brand(browser: Browser, origin: str, *, pulses: bool = False, snapshots: Path | None = None) -> None:
    """Run branding assertions on an existing test browser and local fixture."""
    check_mark(browser, origin)
    check_guide_menu(browser)
    check_routes(browser, origin, snapshots)
    if pulses:
        check_pulses(browser, origin)
        check_first_comparison(browser, origin, snapshots)


def main() -> None:
    """Run Chromium and WebKit checks against a disposable starter service."""
    origin = os.environ["CONTEXTPLAY_WEB_URL"].rstrip("/")
    output = os.environ.get("CONTEXTPLAY_BRAND_SCREENSHOTS")
    snapshots = Path(output) if output else None
    if snapshots:
        snapshots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        for engine in (playwright.chromium, playwright.webkit):
            browser = engine.launch()
            check_brand(browser, origin, pulses=engine.name == "chromium", snapshots=snapshots)
            browser.close()
    print("Workbench brand, trace motion and responsive navigation passed")


if __name__ == "__main__":
    main()
