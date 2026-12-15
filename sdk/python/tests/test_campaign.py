"""Synthetic scheduling regressions with real virtual-time admission control."""

from __future__ import annotations

from contextplay.campaign import CampaignConfig, Decision, Outcome, Scheduler, SyntheticWorker, Tenant, Trial


def test_default_campaign_executes_all_80000_cases_with_bounded_state() -> None:
    """Exercise all trial identities and injected incidents without storing the grid in memory."""
    report = Scheduler(CampaignConfig()).run()
    counts = report["counts"]
    assert report["started_trials"] == report["planned_trials"] == 80_000
    assert report["attempts"] == 81_200
    assert report["unstarted_trials"] == 0
    assert 39.0 < report["logical_attempts_per_second"] <= 40.0
    assert counts["peak_provider_inflight"] <= 80
    assert counts["peak_trial_slots"] <= 80
    assert counts["peak_scheduled_events"] <= 80
    assert counts["slow_attempt"] == 2080
    assert counts["uncertain"] == 960
    assert counts["complete"] + counts["reconciled_complete"] + counts["failed"] + counts["ambiguous"] == 80_000
    assert [tenant["trials_started"] for tenant in report["tenants"].values()] == [20_000] * 4


def test_uncertain_attempts_reconcile_request_id_before_retry_or_stop() -> None:
    """Only a confirmed absent receipt permits retry; ambiguous results are terminal."""
    class Worker(SyntheticWorker):
        def start(self, trial: Trial) -> tuple[int, Outcome]:
            return (20, "uncertain") if trial.attempts == 1 else (10, "complete")

        def reconcile(self, request_id: str) -> Decision:
            return {"0:0:0:1": "complete", "1:0:0:1": "safe_retry", "2:0:0:1": "unknown"}[request_id]

    config = CampaignConfig(cases=3, variants=1, repeats=1, max_inflight=2, max_trial_slots=2,
                            tenants=[Tenant(id="fixture", max_active=3)], trace_limit=128,
                            reconcile_ms=30, reconcile_polls=2, base_backoff_ms=50)
    report = Scheduler(config, Worker(seed=1)).run()
    trace = report["trace"]
    attempts = [event["request_id"] for event in trace if event["action"] == "attempt"]
    assert attempts == ["0:0:0:1", "1:0:0:1", "2:0:0:1", "1:0:0:2"]
    agreement = next(event for event in trace if event.get("decision") == "safe_retry")
    renewed = next(event for event in trace if event["action"] == "attempt" and event["number"] == 2)
    assert agreement["request_id"] == "1:0:0:1"
    assert renewed["at_ms"] - agreement["at_ms"] >= 50
    assert report["counts"]["reconciled_complete"] == report["counts"]["ambiguous"] == 1


def test_fair_admission_enforces_shared_rates_and_independent_tenant_quotas() -> None:
    """Round robin distributes an undersized attempt budget without hoarding slots."""
    class Worker(SyntheticWorker):
        def start(self, trial: Trial) -> tuple[int, Outcome]:
            return (1, "complete")

    config = CampaignConfig(
        cases=10, variants=1, repeats=1,
        tenants=[Tenant(id="first", max_active=1, max_attempts=2), Tenant(id="second", max_active=2)],
        calls_per_second=2, tokens_per_second=150, token_burst=319,
        max_inflight=2, max_trial_slots=2, max_attempts=4, trace_limit=100,
    )
    report = Scheduler(config, Worker(seed=1)).run()
    attempts = [event for event in report["trace"] if event["action"] == "attempt"]
    assert [event["tenant"] for event in attempts] == ["first", "second", "first", "second"]
    assert report["unstarted_trials"] == 6
    assert report["tenants"]["first"]["peak_active"] == 1
    for start, first in enumerate(attempts):
        token_total = 0
        for index, last in enumerate(attempts[start:], start):
            elapsed = (last["at_ms"] - first["at_ms"]) / 1000
            token_total += last["tokens"]
            assert index - start + 1 <= config.call_burst + config.calls_per_second * elapsed
            assert token_total <= config.token_burst + config.tokens_per_second * elapsed


def test_attempt_budget_is_debited_before_provider_and_pending_retry_is_terminal() -> None:
    """A transient failure consumes a real attempt and cannot bypass the global ceiling."""
    class Worker(SyntheticWorker):
        def start(self, trial: Trial) -> tuple[int, Outcome]:
            assert trial.attempts == 1
            return (10, "retryable")

    config = CampaignConfig(cases=4, variants=1, repeats=1, max_attempts=1, trace_limit=16)
    report = Scheduler(config, Worker(seed=1)).run()
    assert report["attempts"] == 1
    assert report["unstarted_trials"] == 3
    assert report["counts"]["attempt_budget_exhausted"] == 1
