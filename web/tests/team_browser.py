"""Run an authenticated, asynchronous browser job on the disposable team test cluster."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, expect, sync_playwright

from platform_browser import click, navigate, submit


def connect(page: Page, token: str) -> None:
    """Enter a per-tab credential through the visible workspace settings."""
    page.locator('[data-action="connect"]').first.click()
    page.get_by_label("Bearer token", exact=True).fill(token)
    submit(page, "Connect")


def check_objectives(page: Page, operations: dict[str, Any]) -> None:
    """Exercise live objectives, plus deterministic warning and privacy states."""
    section = page.get_by_role("region", name="Service objectives")
    expect(section.get_by_role("heading", name="Interactive queue")).to_be_visible()
    expect(section.get_by_role("heading", name="Release propagation")).to_be_visible()
    expect(section.get_by_text("first-claim p95", exact=False)).to_be_visible()

    private = "private-objective-fixture"
    measured = {
        "status": "partial", "as_of_minute_unix": 1_790_000_000, "window_minutes": 43_200,
        "goals": {"registry_success": 0.9995},
        "registry": {"eligible": 100, "success_fraction": 0.97, "p95_upper_ms": 150},
        "plan": {"p95_upper_ms": 250, "within_target_fraction": 0.95},
        "capture_requests": {"eligible": 4, "success_fraction": 1, "p95_upper_ms": 50},
        "summary": {"success": 11}, "trace": {"success": 12},
        "local_export": {"pending": 1, "dropped": 2, "unconfirmed": 3},
        "queue": {"status": "missed", "p95_ms": 15_000, "target_ms": 10_000, "admitted": 4, "on_time": 2,
                  "pending": 1, "overdue": 1, "unclaimed_older_than_window": 1,
                  "quota": {"blocked_jobs": 1, "episodes": 2, "observed_wait_ms": 550}},
        "registry_burn": {"status": "alert", "threshold": 14.4,
                          "short": {"minutes": 5, "multiple": 20},
                          "long": {"minutes": 60, "multiple": 15}},
        "distribution": {"enabled": True, "target_percent": 99, "cohort_may_be_partial": True, "updates": [{
            "generation": 6, "region": "test-local", "published_at": 1_790_000_000,
            "eligible": 4, "acknowledged": 1, "pending": 1, "late": 1, "unconfirmed": 1,
            "release_ref": private, "workflow": private, "process": private, "actor": private,
        }]},
        "request_body": private,
    }
    intake = {
        "enabled": True, "epoch": 3, "policy_sha256": private,
        "limits": {"batches_per_minute": 24, "events_per_minute": 700, "bytes_per_minute": 8388608,
                   "snapshot_bytes": 67108864},
        "batches_60s": 24, "events_60s": 91, "bytes_60s": 524288,
        "snapshot_bytes": 2097152, "receipt_bytes": 1048576, "available_bytes": 63963136,
        "registry_rows": 3, "registry_bytes": 65536,
    }
    fixture = {"objectives": measured, "collector": intake}
    page.route("**/operations", lambda route: route.fulfill(json={**operations, **fixture}))
    click(page, "refresh-operations")
    expect(section.get_by_text("Partial observations", exact=True)).to_be_visible()
    expect(section.get_by_text("Elevated error-budget burn", exact=True)).to_be_visible()
    expect(section.get_by_text("97%", exact=True)).to_be_visible()
    expect(section.get_by_text("≤ 150 ms", exact=True)).to_be_visible()
    expect(section.get_by_text("Accepted summaries", exact=True).locator("..").locator("dd")).to_have_text("11")
    expect(section.get_by_text("first-claim p95", exact=False)).to_be_visible()
    expect(section.get_by_text("≥ 15 s", exact=True)).to_be_visible()
    expect(section.get_by_text("Observed quota wait", exact=True).locator("..").locator("dd")).to_have_text("550 ms")
    expect(section.get_by_text("1 of 4 acknowledged on time", exact=True)).to_be_visible()
    expect(section.get_by_role("progressbar", name="On-time release acknowledgements")).to_have_attribute("value", "1")
    warning = section.get_by_text("Measurement capacity reached.", exact=False)
    expect(warning).to_be_visible()
    panel = page.get_by_role("region", name="Collector capacity")
    expect(panel.get_by_text("At limit", exact=True)).to_be_visible()
    expect(panel.get_by_text("3 MiB / 64 MiB", exact=True)).to_be_visible()
    expect(panel.get_by_text("64 KiB / 64 MiB", exact=True)).to_be_visible()
    expect(panel.get_by_role("progressbar", name="Registry copies")).to_have_attribute("value", "65536")
    expect(panel.get_by_role("progressbar", name="Batches")).to_have_attribute("value", "24")
    assert private not in page.content()
    for width in (320, 768, 1440):
        page.set_viewport_size({"width": width, "height": 940})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), width
        assert section.evaluate("(node) => node.scrollWidth <= node.clientWidth"), width
        assert panel.evaluate("(node) => node.scrollWidth <= node.clientWidth"), width

    fixture["objectives"] = {"status": "observed", "distribution": {"enabled": True, "cohort_may_be_partial": True, "updates": []}}
    click(page, "refresh-operations")
    expect(section.get_by_text("No samples yet", exact=True)).to_be_visible()
    expect(warning).to_be_visible()
    expect(section.get_by_text("No recent release updates measured.", exact=True)).to_be_visible()

    intake.pop("snapshot_bytes")
    intake.pop("available_bytes")
    fixture["objectives"] = {"status": "unavailable"}
    click(page, "refresh-operations")
    expect(section.get_by_text("Unavailable", exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="Job queue", exact=True)).to_be_visible()
    expect(panel.get_by_text("Storage usage is unavailable.", exact=True)).to_be_visible()
    fixture["objectives"] = None
    click(page, "refresh-operations")
    expect(section).not_to_be_attached()
    expect(panel).to_be_visible()
    fixture["collector"] = None
    click(page, "refresh-operations")
    expect(section).not_to_be_attached()
    expect(panel).not_to_be_attached()
    page.unroute("**/operations")


def main() -> None:
    """Verify the authenticated job journey and clear all payloads on a role change."""
    with sync_playwright() as driver:
        browser = driver.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 940})
        errors: list[str] = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        base = os.environ["CONTEXTPLAY_WEB_URL"].rstrip("/")
        observer = os.environ["CONTEXTPLAY_OBSERVER_TOKEN"]
        response = page.request.get(
            base + "/v1/projects/studio/operations",
            headers={"Authorization": "Bearer " + observer},
        )
        assert response.ok, response.status
        completed = response.json()["jobs"]["complete"]
        cancelled = response.json()["jobs"]["cancelled"]
        assert response.json()["jobs"]["queued"] == 0
        page.goto(base)
        connect(page, os.environ["CONTEXTPLAY_AUTHOR_TOKEN"])
        expect(page.get_by_role("heading", name="Analysis", exact=True)).to_be_visible(timeout=15000)
        with page.expect_response(lambda response: response.url.endswith("/plans")) as preview:
            click(page, "plan", "workflow")
        plan = preview.value.json()
        page.get_by_label("Queue on team worker").check(timeout=15000)
        with page.expect_response(lambda res: res.url.endswith("/jobs") and res.request.method == "POST") as pending:
            page.get_by_role("button", name="Execute run", exact=True).click()
        assert pending.value.status == 202
        assert pending.value.request.post_data_json == {
            "operation": "runs",
            "request": {"plan": plan["id"], "expected_plan_digest": plan["plan_digest"]},
        }
        subprocess.run(
            [Path("target/debug/contextplay"), "worker", "--team", os.environ["CONTEXTPLAY_TEAM_FILE"], "--once"],
            check=True, timeout=90,
        )
        result = page.locator("#run-result")
        expect(result).to_be_visible(timeout=25000)
        expect(result.get_by_text("Model calls", exact=True).first.locator("..")).to_contain_text("8")
        completed_run_id = result.get_attribute("data-run")
        click(page, "plan", "workflow")
        page.get_by_label("Queue on team worker").check(timeout=15000)
        with page.expect_response(lambda res: res.url.endswith("/jobs") and res.request.method == "POST") as queued:
            page.get_by_role("button", name="Execute run", exact=True).click()
        job = queued.value.json()["id"]
        with page.expect_response(lambda res: res.url.endswith("/jobs/" + job + "/cancel")) as cancellation:
            page.get_by_role("button", name="Cancel job", exact=True).click()
        assert cancellation.value.json()["state"] == "cancelled"
        expect(page.get_by_role("dialog")).not_to_be_visible()
        expect(result).to_have_attribute("data-run", completed_run_id)
        click(page, "plan", "workflow")
        page.get_by_label("Queue on team worker").check(timeout=15000)
        with page.expect_response(lambda res: res.url.endswith("/jobs") and res.request.method == "POST") as second:
            page.get_by_role("button", name="Execute run", exact=True).click()
        assert second.value.status == 202
        second_job = second.value.json()["id"]
        expect(page.get_by_role("button", name="Close progress", exact=True)).to_be_enabled()
        page.get_by_role("button", name="Close progress", exact=True).click()
        rejected_poll: list[str] = []
        page.on("request", lambda request: rejected_poll.append(request.url) if (
            request.url.endswith("/jobs/" + second_job) and request.headers.get("authorization") == "Bearer " + observer
        ) else None)
        connect(page, observer)
        expect(page.get_by_text("Workflow details unavailable", exact=True)).to_be_visible()
        expect(result).not_to_be_attached()
        expect(page.locator("#dimension-value")).not_to_be_attached()
        expect(page.get_by_role("heading", name="Branches", exact=True)).to_be_visible()
        expect(page.get_by_text("Integration observations", exact=False).first).to_be_visible()
        expect(page.get_by_role("button", name="Import workflow", exact=True)).not_to_be_attached()
        expect(page.locator("dialog")).to_be_empty()
        navigate(page, "Operations")
        expect(page.get_by_role("heading", name="Job queue", exact=True)).to_be_visible(timeout=15000)
        queue = page.get_by_text("Queued", exact=True).locator("..")
        expect(queue.locator("dd")).to_have_text("1")
        expect(page.get_by_text("Complete", exact=True).first.locator("..").locator("dd")).to_have_text(str(completed + 1))
        expect(page.get_by_text("Cancelled", exact=True).locator("..").locator("dd")).to_have_text(str(cancelled + 1))
        subprocess.run(
            [Path("target/debug/contextplay"), "worker", "--team", os.environ["CONTEXTPLAY_TEAM_FILE"], "--once"],
            check=True, timeout=90,
        )
        click(page, "refresh-operations")
        expect(queue.locator("dd")).to_have_text("0")
        expect(page.get_by_text("Queue empty", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="Capture coverage", exact=True)).to_be_visible()
        expect(page.get_by_text("Unmeasured", exact=True).first).to_be_visible()
        if "coverage" in response.json():
            expect(page.get_by_role("table").get_by_role("rowheader", name="langgraph", exact=True)).to_be_visible()
        assert not rejected_poll, rejected_poll
        expect(result).not_to_be_attached()
        for width in (320, 768, 1440):
            page.set_viewport_size({"width": width, "height": 940})
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        check_objectives(page, page.request.get(
            base + "/v1/projects/studio/operations",
            headers={"Authorization": "Bearer " + observer},
        ).json())
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    main()
