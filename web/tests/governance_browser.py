"""Submit governed actions in the workbench against the isolated governance suite."""

from __future__ import annotations

import json
import os
from typing import Any

from playwright.sync_api import Page, expect, sync_playwright

from platform_browser import click, navigate, open_panel, run
from team_browser import connect


def open_action(page: Page, operation: str, body: dict[str, Any], signed_plan: str | None) -> str:
    """Populate the real form with the supplied evidence and return its submit label."""
    if operation in {"reviews", "signoffs"}:
        signoff = operation == "signoffs"
        click(page, "signoff" if signoff else "review")
        page.get_by_label("Experiment", exact=True).select_option(body["experiment"])
        page.get_by_label("Environment", exact=True).select_option(body["environment"])
        page.get_by_label("Decision", exact=True).select_option(body["decision"])
        if signoff:
            page.get_by_label("Signoff duty").select_option(body["duty"])
        if "notes" in body:
            page.locator("#review-notes").fill(body["notes"])
        if signed_plan:
            page.get_by_label("Reuse a signed plan").select_option(signed_plan)
        else:
            for key, value in body.get("plan", {}).items():
                page.locator(f"#release-{key}").fill(value)
        return "Record signoff" if signoff else "Record review"
    if operation == "followups":
        page.locator(f'[data-action="followup"][data-value="{body["incident_id"]}"]').click()
        page.get_by_label("Follow-up notes").fill(body["notes"])
        return "Record follow-up"
    env = body["environment"]
    if operation == "revoke":
        page.locator(f'[data-action="revoke"][data-environment="{env}"]').click()
        page.locator("#revoke-version").select_option(body["version"])
        page.locator("#revoke-reason").fill(body["reason"])
    else:
        action = body["action"]
        page.locator(f'[data-action="transition"][data-environment="{env}"][data-value="{action}"]').click()
        if action != "rollback":
            page.locator("#transition-review").select_option(body["review"])
            return "Stage"
        page.locator("#transition-version").select_option(body["version"])
    assert not page.locator("#dialog form").evaluate("form => form.checkValidity()")
    page.locator("#incident-reference").fill(body["incident"])
    for key, value in body["health"].items():
        page.locator("#health-" + key.replace("_", "-")).fill(str(value))
    return "Revoke version" if operation == "revoke" else "Roll back"


def main() -> None:
    """Verify request body, response, and responsive layout in the selected engine."""
    fixture = json.loads(os.environ["CONTEXTPLAY_GOVERNANCE_BROWSER_FIXTURE"])
    operation, body = fixture["operation"], fixture["body"]
    with sync_playwright() as playwright:
        browser = getattr(playwright, fixture["engine"]).launch()
        page = browser.new_page(viewport={"width": 1440, "height": 940})
        page.goto(fixture["origin"])
        connect(page, fixture["token"])
        if operation == "scopes":
            open_panel(page, "execution")
            upstream = page.get_by_label("Scoped upstream input", exact=True)
            upstream.select_option("")
            expect(upstream).to_be_visible(timeout=15_000)
            with page.expect_response(lambda response: response.url.endswith("/plans")) as refused:
                click(page, "plan", "prompt")
            assert refused.value.json()["code"] in {"BOUNDARY_REQUIRED", "INCOMPLETE_INPUT"}
            upstream.select_option("sample")
            scopes = [("prompt", 1), ("workflow", 8)]
            if fixture["engine"] == "webkit":
                scopes.reverse()
            for scope, calls in scopes:
                run(page, scope, calls)
            print("{}")
            browser.close()
            return
        navigate(page, "Releases")
        submit = open_action(page, operation, body, fixture.get("signed_plan"))
        dialog = page.get_by_role("dialog")
        if fixture.get("before_submit"):
            before = fixture["before_submit"]
            result = page.request.post(
                fixture["flow"] + before["operation"], data=before["body"],
                headers={"Authorization": "Bearer " + before["token"],
                         "Idempotency-Key": before["key"], "If-Match": str(before["body"]["expected_generation"])},
            )
            assert result.ok, result.text()
        for width in (320, 768, 1440):
            page.set_viewport_size({"width": width, "height": 940})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
            assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth + 1"), width
        page.set_viewport_size({"width": 320, "height": 940})
        with page.expect_response(lambda response: response.url.endswith("/" + operation)
                                  and response.request.method == "POST") as received:
            dialog.get_by_role("button", name=submit, exact=True).click()
        response = received.value
        result = response.json()
        assert response.status in fixture.get("status", [200]), result
        sent = response.request.post_data_json
        assert {key: value for key, value in sent.items() if key != "notes" or key in body} == body, sent
        if response.ok:
            expect(dialog).not_to_be_visible()
        else:
            expect(dialog.locator("#dialog-error")).to_be_visible()
        print(json.dumps({"result": result, "key": response.request.headers["idempotency-key"]}))
        browser.close()


if __name__ == "__main__":
    main()
