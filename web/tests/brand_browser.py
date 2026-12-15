"""Verify brand and responsive navigation on both production workbench routes."""

from __future__ import annotations

import os
from pathlib import Path

from playwright.sync_api import Browser, Page, expect, sync_playwright

from platform_browser import click, navigate, run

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
            assert page.locator("html").evaluate("(el) => getComputedStyle(el).backgroundColor") in {
                "rgba(0, 0, 0, 0)", "rgb(250, 249, 246)",
            }
            assert page.locator(".sidebar .brand img").get_attribute("src") == "/mark.svg"
            if width < 900:
                menu = page.get_by_role("button", name="Toggle navigation")
                expect(page.locator(".mobile-mark")).to_be_visible()
                menu.click()
                expect(page.get_by_role("navigation", name="Workspace")).to_be_visible()
                page.keyboard.press("Escape")
                expect(menu).to_be_focused()
                expect(menu).to_have_attribute("aria-expanded", "false")
            for index, (label, route) in enumerate(routes):
                navigate(page, label)
                expect(main).to_have_attribute("data-screen", route)
                expect(main.locator("h1")).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (surface, route, width)
                if snapshots and (index == 0 or width == 1440):
                    name = "studio" if surface == "/slides.html" else "platform"
                    page.evaluate("window.scrollTo(0, 0)")
                    page.screenshot(path=snapshots / f"{browser.browser_type.name}-{name}-{route}-{width}.png",
                                    animations="disabled", full_page=True)
            page.close()


def check_mark(browser: Browser, origin: str) -> None:
    """Verify that the shared SVG animates only with a motion preference."""
    page = browser.new_page(reduced_motion="no-preference")
    page.goto(origin + "/mark.svg")
    layer = page.locator("svg .layer").first
    expect(layer).to_have_css("animation-name", "layer-in")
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
    run(page, "workflow", 8)
    pulses = page.evaluate("tracePulses")
    assert {node for node, _ in pulses} == {"research", "source_review", "analysis", "writing", "editing"}
    assert all(duration == 200 for _, duration in pulses)
    navigate(page, "Runs")
    navigate(page, "Playground")
    assert page.evaluate("tracePulses") == pulses

    page.goto(origin + "/slides.html")
    result = execute_slide(page, "plan-prompt")
    assert result["candidate"]["trace"] == ["title"]
    assert page.evaluate("tracePulses") == [["title", 200]]

    page.emulate_media(reduced_motion="reduce")
    page.reload()
    execute_slide(page, "plan-workflow")
    assert page.evaluate("tracePulses") == []
    page.close()


def check_brand(browser: Browser, origin: str, *, pulses: bool = False, snapshots: Path | None = None) -> None:
    """Run branding assertions on an existing test browser and local fixture."""
    check_mark(browser, origin)
    check_routes(browser, origin, snapshots)
    if pulses:
        check_pulses(browser, origin)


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
