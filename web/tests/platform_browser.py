"""Exercise persisted ContextPlay platform journeys against a disposable service."""

import json

from playwright.sync_api import Browser, Locator, Page, Route, expect


def open_panel(page: Page, name: str) -> None:
    """Open a progressive disclosure without toggling an already open panel."""
    panel = page.locator(f'details[data-panel="{name}"]')
    if not panel.evaluate("(node) => node.open"):
        panel.locator("summary").first.click()
    expect(panel).to_have_attribute("open", "")


def reveal_control(page: Page, control: Locator) -> None:
    """Open the disclosures between a tested control and the active page."""
    panels = control.evaluate("""node => {
        const closed = [];
        while ((node = node.parentElement)) {
            if (node.matches('details[data-panel]:not([open])')) closed.unshift(node.dataset.panel);
        }
        return closed;
    }""")
    for name in panels:
        open_panel(page, name)


def click(page: Page, action: str, value: str = "") -> None:
    """Activate a named platform action."""
    selector = f'[data-action="{action}"]'
    if value:
        selector += f'[data-value="{value}"]'
    target = page.locator(selector)
    reveal_control(page, target)
    target.click()


def navigate(page: Page, label: str) -> None:
    """Follow workspace navigation in either desktop or mobile layout."""
    navigation = page.get_by_role("navigation", name="Workspace")
    if not navigation.is_visible():
        page.get_by_role("button", name="Toggle navigation").click()
    target = navigation.get_by_role("link", name=label, exact=True)
    if not target.count() and navigation.locator("[data-panel=tools]").count():
        open_panel(page, "tools")
    reveal_control(page, target)
    target.click()


def submit(page: Page, label: str) -> None:
    """Submit the open dialog by its primary action."""
    page.get_by_role("dialog").get_by_role("button", name=label, exact=True).click()
    expect(page.get_by_role("dialog")).not_to_be_visible(timeout=25_000)


def run(page: Page, scope: str, expected: int) -> None:
    """Create and confirm a real plan, then verify its persisted call count."""
    before = page.locator("#run-result")
    previous = before.get_attribute("data-run") if before.count() else None
    with page.expect_response(lambda response: response.url.endswith("/plans")) as preview:
        click(page, "plan", scope)
    plan = preview.value.json()
    assert isinstance(plan["plan_digest"], str) and len(plan["plan_digest"]) == 64
    expect(page.get_by_role("heading", name="Review execution plan")).to_be_visible(timeout=12_000)
    with page.expect_request(lambda request: request.url.endswith("/runs") and request.method == "POST") as dispatched:
        submit(page, "Execute run")
    assert dispatched.value.post_data_json == {
        "plan": plan["id"], "expected_plan_digest": plan["plan_digest"],
    }
    result = page.locator("#run-result")
    expect(result).to_be_visible()
    if previous:
        expect(result).not_to_have_attribute("data-run", previous)
    expect(result.get_by_text("Model calls", exact=True).first.locator("..")).to_contain_text(str(expected))


def dimensions(page: Page) -> None:
    """Stage one field at a time and preserve individual selection across calls."""
    expect(page.locator("#agent-picker")).to_have_value("analysis")
    original = page.locator("#dimension-value").input_value()
    page.get_by_label("System prompt", exact=True).fill("Name evidence and limitations in a concise analysis.")
    for key, expected in [
        ("user_prompt", "User prompt"),
        ("few_shot", "Few-shot"),
        ("rag", "Retrieval"),
        ("memory", "Memory"),
        ("tools", "Tools"),
        ("history", "History"),
        ("model", "Model"),
        ("upstream", "Upstream"),
        ("output_schema", "Output schema"),
        ("context_window", "Context window"),
    ]:
        click(page, "dimension", key)
        expect(page.locator("#dimension-title")).to_have_text(expected)
    click(page, "dimension", "memory")
    page.get_by_role("button", name="Add memory item").click()
    page.get_by_label("Memory text", exact=True).last.fill("This browser session uses synthetic research.")
    click(page, "dimension", "system_prompt")
    expect(page.locator("#dimension-value")).not_to_have_value(original)
    page.get_by_label("Model call", exact=True).select_option("verify")
    expect(page.locator("#dimension-value")).to_have_value("Check that the analysis qualifies its synthetic sources.")
    page.get_by_label("Model call", exact=True).select_option("analyze")
    expect(page.locator("#dimension-value")).to_have_value("Name evidence and limitations in a concise analysis.")


def import_dataset(page: Page, name: str, split: str, case: str, query: str) -> None:
    """Create a source-checked dataset through the browser."""
    click(page, "import-dataset")
    page.get_by_label("Dataset name", exact=True).fill(name)
    page.get_by_label("Split", exact=True).select_option(split)
    page.get_by_label("Cases (JSON array)", exact=True).fill(
        f'[{{"id":"{case}","group":"browser-source","input":{{"query":"{query}"}},"checks":[{{"path":"/report","contains":"{query}"}}]}}]'
    )
    submit(page, "Save dataset version")
    expect(page.get_by_role("heading", name=name, exact=True)).to_be_visible()


def exercise(page: Page) -> None:
    """Exercise edit, scoped execution, comparison, versioning, studies and release."""
    dimensions(page)
    # Start a study from an edited call before any ranking dataset exists.
    click(page, "study", "experiments")
    click(page, "create-study-dataset")
    page.get_by_label("Dataset name", exact=True).fill("Browser development")
    page.get_by_label("Cases (JSON array)", exact=True).fill(
        '[{"id":"browser-dev","input":{"query":"battery storage"},'
        '"checks":[{"path":"/report","contains":"battery storage"}]}]'
    )
    page.get_by_role("button", name="Save dataset version", exact=True).click()
    expect(page.get_by_role("heading", name="Create experiment matrix", exact=True)).to_be_visible(timeout=12_000)
    expect(page.get_by_label("Ranking dataset", exact=True)).to_contain_text("Browser development")
    expect(page.get_by_label("Context path", exact=True)).to_have_value("/analysis/analyze/system_prompt")
    expect(page.get_by_label("Values (JSON array)", exact=True)).to_have_value(
        '[\n  "Name evidence and limitations in a concise analysis.",\n  "Identify the evidence, finding and limitation."\n]'
    )
    expect(page.get_by_label("Include open draft overrides")).to_be_checked()
    page.get_by_role("button", name="Cancel", exact=True).click()
    upstream = page.get_by_label("Scoped upstream input", exact=True)
    upstream.select_option("sample")
    run(page, "prompt", 1)
    latest = page.locator("#run-result")
    latest.get_by_text("Consumed sources and reads", exact=True).click()
    latest.get_by_text("Invocation provenance", exact=True).click()
    expect(latest.get_by_text("direct_input", exact=False).filter(visible=True).first).to_be_visible()
    run(page, "workflow", 8)
    navigate(page, "Runs")
    page.get_by_role("button", name="Inspect", exact=True).first.click()
    click(page, "use-boundary")
    expect(page.get_by_label("Scoped upstream input")).not_to_have_value("")
    run(page, "prompt", 1)
    result = page.locator("#run-result")
    expect(result.get_by_text("Name evidence and limitations in a concise analysis.", exact=True)).to_be_visible()
    result.get_by_text("Consumed sources and reads", exact=True).click()
    expect(result.get_by_text("This browser session uses synthetic research.", exact=False).first).to_be_visible()
    run(page, "agent", 2)
    run(page, "downstream", 4)
    baseline = page.get_by_label("Comparison", exact=True)
    baseline.select_option(label=baseline.locator("option").all_text_contents()[-1])
    run(page, "workflow", 8)
    expect(page.get_by_text("Fresh baseline comparison", exact=True)).to_be_visible()

    click(page, "open-run")
    recorded = page.locator("#run-result")
    candidate = recorded.get_by_role("region", name="Candidate model calls")
    message = candidate.locator(".messages > li").filter(
        has_text="Name evidence and limitations in a concise analysis."
    ).first
    message.get_by_role("button", name="Edit source", exact=True).click()
    expect(page.get_by_role("heading", name="Discard unsaved draft?")).to_be_visible()
    page.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.get_by_role("heading", name="Run details")).to_be_visible()
    message.get_by_role("button", name="Edit source", exact=True).click()
    submit(page, "Discard and switch")
    expect(page.get_by_label("Model call", exact=True)).to_have_value("analyze")
    expect(page.locator("#dimension-title")).to_have_text("System prompt")
    expect(page.locator("#dimension-value")).to_have_value("Name evidence and limitations in a concise analysis.")
    page.locator("#dimension-value").fill("Explain the evidence and limits of the estimate.")
    navigate(page, "Runs")
    page.get_by_role("button", name="Save regression case", exact=True).click()
    expect(page.get_by_text("Recorded workflow input", exact=True)).to_be_visible()
    expect(page.get_by_role("dialog")).to_contain_text("battery storage")
    page.get_by_label("Dataset name", exact=True).fill("Recorded regression")
    page.get_by_label("Output checks (JSON array)", exact=True).fill(
        '[{"path":"","exists":true}]'
    )
    submit(page, "Save dataset version")
    expect(page.get_by_role("heading", name="Recorded regression", exact=True)).to_be_visible()
    navigate(page, "Playground")
    click(page, "study", "optimize")
    ranking = page.get_by_label("Ranking dataset", exact=True)
    ranking.select_option(label="Recorded regression · Development · 1 cases")
    page.get_by_label("Scope", exact=True).select_option("prompt")
    submit(page, "Run optimization")
    decision = page.get_by_role("region", name="Release decision")
    expect(decision).to_contain_text("Review Required")
    expect(decision).to_contain_text("Full Workflow Required")
    expect(decision).to_contain_text("Independent Holdout Required")
    navigate(page, "Playground")

    click(page, "save-version")
    submit(page, "Save version")
    expect(page.locator("#draft-state")).to_have_text("Synced")
    navigate(page, "Versions")
    click(page, "new-branch")
    page.get_by_label("Branch name", exact=True).fill("browser-alternative")
    submit(page, "Create branch")
    expect(page.get_by_role("heading", name="browser-alternative", exact=True)).to_be_visible()
    click(page, "compare")
    submit(page, "Compare")
    expect(page.get_by_role("heading", name="Version comparison", exact=True)).to_be_visible()
    click(page, "merge")
    page.get_by_label("Target branch", exact=True).select_option("browser-alternative")
    submit_merge = page.get_by_role("button", name="Preview merge", exact=True)
    submit_merge.click()
    expect(page.get_by_role("heading", name="Review branch merge", exact=True)).to_be_visible(timeout=12_000)
    submit(page, "Merge into branch")
    expect(page.get_by_text("Generation 2", exact=False).first).to_be_visible()

    navigate(page, "Datasets")
    import_dataset(page, "Browser holdout", "holdout", "browser-held", "grid storage")
    navigate(page, "Playground")
    click(page, "study", "experiments")
    page.get_by_label("Independent holdout", exact=True).select_option(index=1)
    with page.expect_response(lambda response: response.url.endswith("/experiments") and response.request.method == "POST") as created:
        submit(page, "Run matrix")
    expect(page.get_by_role("heading", name="Experiment results", exact=True)).to_be_visible()
    expect(page.locator("#experiment-result")).to_contain_text("Ready for review", timeout=20_000)
    holdout = page.get_by_role("region", name="Holdout paired quality")
    expect(holdout).to_contain_text("Independent source groups")
    expect(holdout).to_contain_text("1 / 1")
    expect(holdout).to_contain_text("Too few independent source groups.")
    # Render the paired floor rejection from a synthetic response without creating a second study.
    denied = created.value.json()
    denied["id"] = "browser-floor-rejection"
    denied["evidence"] = None
    denied["release_decision"] = {"status": "rejected", "reasons": ["PAIRED_QUALITY_FLOOR_FAILED"]}
    denied["holdout"]["paired_quality"].update({
        "lower_bound": -0.1, "floor": 0.0, "estimate": 0.1, "passes": False,
        "independent_groups": 5, "unavailable_reason": None,
    })
    pattern = "**/platform/workflows/research/experiments"
    def render_denial(route: Route) -> None:
        """Return the synthetic denial without issuing another study."""
        route.fulfill(json=denied)

    page.route(pattern, render_denial)
    try:
        navigate(page, "Playground")
        click(page, "study", "experiments")
        page.get_by_label("Independent holdout", exact=True).select_option(index=1)
        submit(page, "Run matrix")
        expect(page.get_by_role("region", name="Release decision")).to_contain_text("Paired Quality Floor Failed")
        expect(holdout).to_contain_text("95% lower bound")
        expect(holdout).to_contain_text("-10%")
        expect(holdout).to_contain_text("Below or equal to release floor")
        width = page.viewport_size
        for view in (320, 768, 1440):
            page.set_viewport_size({"width": view, "height": 960})
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        if width:
            page.set_viewport_size(width)
    finally:
        page.unroute(pattern, render_denial)
    navigate(page, "Playground")
    click(page, "dimension", "model")
    page.get_by_label("Temperature", exact=True).fill("0.4")
    click(page, "study", "optimize")
    expect(page.get_by_label("Context path", exact=True)).to_have_value("/analysis/analyze/model")
    expect(page.get_by_label("Include open draft overrides")).to_be_checked()
    page.get_by_label("Ranking dataset", exact=True).select_option(label="Recorded regression · Development · 1 cases")
    submit(page, "Run optimization")
    expect(page.locator("#experiment-result")).to_contain_text("Winner")
    expect(page.get_by_role("region", name="Release decision")).to_contain_text("Independent Holdout Required")

    navigate(page, "Releases")
    expect(page.get_by_text("No transitions yet", exact=True)).to_be_visible()
    for environment in ("staging", "production"):
        click(page, "review")
        page.get_by_label("Experiment", exact=True).select_option(
            label=page.get_by_label("Experiment", exact=True).locator('option').filter(has_text="Evidence ready").first.inner_text()
        )
        page.get_by_label("Environment", exact=True).select_option(environment)
        submit(page, "Record review")
    stage = page.get_by_role("button", name="Stage", exact=True)
    stage.click()
    submit(page, "Stage")
    page.get_by_role("button", name="Canary", exact=True).click()
    submit(page, "Canary")
    expect(page.get_by_text("10%", exact=True)).to_be_visible()
    page.get_by_role("button", name="Promote", exact=True).click()
    submit(page, "Promote")
    expect(page.get_by_text("Generation 2", exact=True)).to_be_visible()
    page.get_by_role("button", name="Roll back", exact=True).last.click()
    submit(page, "Roll back")
    expect(page.get_by_text("Generation 3", exact=True)).to_be_visible()
    click(page, "resolve")
    page.get_by_role("button", name="Resolve pin", exact=True).last.click()
    expect(page.get_by_role("heading", name="Resolved environment pin", exact=True)).to_be_visible()
    page.get_by_role("button", name="Close", exact=True).last.click()
    page.get_by_role("button", name="Revoke version in Production", exact=True).click()
    page.get_by_label("Version to revoke", exact=True).select_option(index=1)
    page.get_by_label("Reason", exact=True).fill("Synthetic revocation verification")
    submit(page, "Revoke version")
    expect(page.get_by_text("Generation 4", exact=True)).to_be_visible()


def stale_plan(page: Page) -> None:
    """Discard the response of a plan started for a previous selection."""
    held: list[Route] = []
    pattern = "**/platform/workflows/research/plans"

    def intercept(route: Route) -> None:
        """Hold only plan creation."""
        if route.request.method == "POST":
            held.append(route)
        else:
            route.continue_()

    page.route(pattern,intercept)
    click(page,"plan","workflow")
    expect(page.locator('[data-action="plan"][data-value="workflow"]')).to_have_attribute("aria-busy","true")
    expect(page.locator("#announcement")).to_have_text("Preparing execution plan.")
    click(page,"agent","research")
    assert held
    with page.expect_response(lambda response: response.url.endswith("/plans")):
        held[0].continue_()
    page.unroute(pattern,intercept)
    expect(page.get_by_role("dialog")).not_to_be_visible()
    expect(page.locator("#agent-picker")).to_have_value("research")


def failed_loads(page: Page, url: str) -> None:
    """Show load failures at startup and after a dialog has closed."""
    failure = "Synthetic load failure"

    def deny(route: Route) -> None:
        """Reject a read without changing the service."""
        route.fulfill(status=500, json={"code": "SYNTHETIC", "message": failure})

    def with_copy(route: Route) -> None:
        """List a second workflow whose data the service does not hold."""
        response = route.fetch()
        listed = response.json()
        listed["items"].append({**listed["items"][0], "id": "copy"})
        route.fulfill(response=response, json=listed)

    held: list[Route] = []

    def hold(route: Route) -> None:
        """Keep a read open until the check answers it."""
        held.append(route)

    def choose() -> None:
        """Pick the workflow from the keyboard's place in the page."""
        picker.focus()
        picker.select_option("research")

    def press() -> None:
        """Refresh from the keyboard."""
        refresh.focus()
        page.keyboard.press("Enter")

    notice = page.locator("main > .notice.error")
    page.route("**/platform/workflows/research/versions", deny)
    page.goto(url + "/?workflow=research")
    expect(notice).to_contain_text(failure, timeout=15_000)
    picker = page.get_by_label("Workflow", exact=True)
    refresh = page.get_by_role("button", name="Refresh workspace")
    for recover, control in ((choose, picker), (press, refresh)):
        expect(picker).to_have_value("")
        expect(picker.locator("option").first).to_have_text("Choose a workflow")
        expect(refresh).to_be_visible()
        expect(page.get_by_text("No workflows available")).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.unroute("**/platform/workflows/research/versions", deny)
        recover()
        expect(page.locator("#agent-picker")).to_have_value("analysis", timeout=15_000)
        expect(picker).to_have_value("research")
        expect(control).to_be_focused()
        expect(notice).to_have_count(0)
        page.route("**/platform/workflows/research/versions", deny)
        page.reload()
        expect(notice).to_contain_text(failure, timeout=15_000)
    page.unroute("**/platform/workflows/research/versions", deny)

    # Refresh retries the workflow that failed, not the default one.
    page.route("**/platform/workflows", with_copy)
    page.goto(url + "/?workflow=copy")
    expect(notice).to_be_visible(timeout=15_000)
    with page.expect_request("**/platform/workflows/copy/versions"):
        refresh.click()
    expect(notice).to_be_visible(timeout=15_000)
    expect(picker).to_have_value("")
    assert "workflow=copy" in page.url, page.url
    page.unroute("**/platform/workflows", with_copy)

    # A workflow list that did not load is not an empty list, and it can be retried.
    page.route("**/platform/workflows", deny)
    page.goto(url)
    expect(notice).to_contain_text(failure, timeout=15_000)
    expect(page.get_by_text("The workflow list did not load.", exact=False)).to_be_visible()
    expect(page.get_by_text("No workflows available")).to_have_count(0)
    page.unroute("**/platform/workflows", deny)
    refresh.click()
    expect(picker).to_have_value("research", timeout=15_000)

    # A pick whose list read fails is still the workflow Refresh retries, though the address never named it.
    page.route("**/platform/workflows", with_copy)
    page.reload()
    expect(picker).to_have_value("research", timeout=15_000)
    page.unroute("**/platform/workflows", with_copy)
    page.route("**/platform/workflows", deny)
    picker.focus()
    picker.select_option("copy")
    expect(notice).to_contain_text(failure, timeout=15_000)
    # The picker is gone, so the keyboard continues from the page content.
    expect(page.locator("#workspace")).to_be_focused()
    page.unroute("**/platform/workflows", deny)
    page.route("**/platform/workflows", with_copy)
    with page.expect_request("**/platform/workflows/copy/versions"):
        refresh.click()
    expect(notice).to_be_visible(timeout=15_000)
    page.unroute("**/platform/workflows", with_copy)

    # Refresh during a load restarts it, so the outcome of the abandoned load cannot show.
    page.route("**/platform/workflows/research/versions", hold)
    with page.expect_request("**/platform/workflows/research/versions"):
        page.goto(url)
    with page.expect_request("**/platform/workflows/research/versions"):
        refresh.click()
    for _ in range(100):
        if len(held) == 2:
            break
        page.wait_for_timeout(50)
    first, second = held
    # Focus the user moves to the sidebar during a load stays there when the page is redrawn.
    runs = page.get_by_role("link", name="Runs")
    runs.focus()
    first.fulfill(status=500, json={"code": "SYNTHETIC", "message": failure})
    second.continue_()
    expect(page.locator("#agent-picker")).to_have_value("analysis", timeout=15_000)
    expect(notice).to_have_count(0)
    expect(runs).to_be_focused()
    page.unroute("**/platform/workflows/research/versions", hold)

    page.route("**/platform/workflows/research/versions/*", deny)
    page.locator("#dimension-value").fill("A draft to discard.")
    navigate(page, "Versions")
    page.locator('[data-action="load-version"]').first.click()
    submit(page, "Discard and switch")
    expect(notice).to_contain_text(failure)
    page.unroute("**/platform/workflows/research/versions/*", deny)

    navigate(page, "Playground")
    page.route("**/platform/workflows/research/versions", deny)
    click(page, "import-observations")
    submit(page, "Import observations")
    expect(notice).to_contain_text("Observations imported. SYNTHETIC · " + failure)
    page.unroute("**/platform/workflows/research/versions", deny)


def short_values(page: Page) -> None:
    """Keep shortened IDs and usage deltas free of partial groups and float noise."""
    ids = page.evaluate("""async () => {
        const {shortId} = await import('/platform-fields.js');
        return ['6515e142-9b7c-4c1e-8f43-2d6a51b0c7de', 'sha256:' + 'ab12'.repeat(16),
          'observed-research', 'long-name-example'].map(shortId);
    }""")
    assert ids == ["6515e142", "ab12ab12ab", "observed-r", "long-name"], ids
    delta = page.evaluate("""async () => {
        const {runBody} = await import('/platform-results.js');
        const arm = metrics => ({status:'completed', output:'', metrics});
        const target = document.createElement('template');
        target.innerHTML = runBody({id:'delta', baseline:arm({tokens:5, latency_ms:0.3, cost_usd:0.3}),
          candidate:arm({tokens:7, latency_ms:0.238, cost_usd:0.300012})}, 'analysis', 'analyze');
        return [...target.content.querySelectorAll('details')]
          .find(node => node.firstElementChild.textContent === 'Usage delta').querySelector('pre').textContent;
    }""")
    assert json.loads(delta) == {"tokens": 2, "latency_ms": -0.062, "cost_usd": 0.000012}, delta


def name_patterns(page: Page) -> None:
    """Check branch and case names in the browser, where an invalid pattern is silently skipped."""
    problems: list[str] = []
    page.on("console", lambda message: problems.append(message.text) if "pattern" in message.text.lower() else None)
    results = page.evaluate("""async () => {
        const {dialogForm} = await import('/platform-dialogs.js');
        const state = {inventory:{}, workflow:{}, base:''};
        const form = document.createElement('form');
        document.body.append(form);
        const results = {};
        for (const [type, id] of [['new-branch', 'branch-name'], ['regression-case', 'regression-id']]) {
            form.innerHTML = dialogForm({type, run:'run', input:{}}, state).body;
            const field = form.querySelector('#' + id);
            results[id] = ['1 bad name', '.', '..', 'x'.repeat(101), 'good-name_2', 'release-1.2', '2026-q1', '...', 'x'.repeat(100)]
              .filter(value => {
                field.value = value;
                return !field.validity.patternMismatch;
              });
            // The rule is stated beside the field, because the browser's own message does not give it.
            results[id].push(document.getElementById(field.getAttribute('aria-describedby')).textContent, field.title);
        }
        form.remove();
        return results;
    }""")
    rule = "Use letters, digits, dots, hyphens or underscores, up to 100 characters."
    accepted = ["good-name_2", "release-1.2", "2026-q1", "...", "x" * 100, rule, rule]
    assert results == {"branch-name": accepted, "regression-id": accepted}, (results, problems)
    assert not problems, problems


def dataset_example(page: Page) -> None:
    """Start a dataset from the workflow input, or from an empty input while that is not valid JSON."""
    inputs = page.evaluate("""async () => {
        const {dialogForm} = await import('/platform-dialogs.js');
        const form = document.createElement('form');
        return ['{"text":"grid storage"}', '{"text": '].map(entryText => {
            form.innerHTML = dialogForm({type:'import-dataset'}, {simpleEntry:false, entryText}).body;
            return JSON.parse(form.querySelector('#dataset-cases').value)[0].input;
        });
    }""")
    assert inputs == [{"text": "grid storage"}, {}], inputs


def check(browser: Browser, url: str, *, extensive: bool = True) -> None:
    """Verify responsive navigation and run complete journeys in the primary browser."""
    page = browser.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    for width in (320, 768, 1440):
        page.set_viewport_size({"width":width,"height":960})
        page.goto(url)
        expect(page.locator("#workflow-picker")).to_have_value("research", timeout=15_000)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        click(page,"agent","source_review")
        open_panel(page, "execution")
        page.locator("#visit").fill("2")
        page.locator("#edit-visits").select_option("one")
        page.locator("#dimension-value").fill("Check the second visit only.")
        with page.expect_response(lambda response: response.url.endswith("/runs") and response.request.method == "POST") as executed:
            run(page, "workflow", 8)
        scoped = executed.value.json()
        assert scoped["baseline"] is None
        assert [call["targeted"] for call in scoped["candidate"]["calls"] if call["agent"] == "source_review"] == [False, True]
        expect(page.get_by_text("Draft applied", exact=False).first).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.locator("#boundary").select_option(scoped["id"])
        run(page, "prompt", 1)
        page.reload()
        expect(page.locator("#workflow-picker")).to_have_value("research", timeout=15_000)
        click(page,"agent","research")
        expect(page.locator("#agent-picker")).to_have_value("research")
        run(page,"prompt",1)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        navigate(page,"Runs")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        navigate(page,"Playground")
    if extensive:
        page.reload()
        expect(page.locator("#agent-picker")).to_have_value("analysis")
        stale_plan(page)
        click(page,"agent","analysis")
        exercise(page)
        page.reload()
        expect(page.get_by_text("Generation 4",exact=True)).to_be_visible()
        navigate(page,"Playground")
        click(page,"import-observations")
        submit(page,"Import observations")
        report = page.get_by_text("Integration observations · 1 run",exact=True)
        expect(report).to_be_visible()
        report.click()
        page.get_by_text("Observed run observed-r",exact=False).first.click()
        expect(page.get_by_text("research / agent",exact=True)).to_be_visible()
        click(page,"import-workflow")
        submit(page,"Register workflow")
        expect(page.locator("#workflow-picker")).to_have_value("summary", timeout=15_000)
        expect(page.locator('[data-action="agent"]')).to_have_count(1)
        run(page,"workflow",1)
        page.reload()
        expect(page.locator("#workflow-picker")).to_have_value("summary")
    failed_loads(page, url)
    short_values(page)
    name_patterns(page)
    dataset_example(page)
    assert not errors, errors
    page.close()
