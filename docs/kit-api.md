# Preview and queue an experiment

The authenticated team API supports five reference operations for the offline Slides title binding and production channel. It also provides input discovery, experiment events and cancellation. The same service retains the original [Slides](api.md) and [registered workflow](platform-api.md) contracts. Local SQLite mode has no shared queue and rejects explicit team profiles. [Public kit contract](kit-public.md)

## Select the wire contract

Use `X-ContextPlay-Contract: kit-v1` on every request in this guide. A successful response echoes the profile once. The [Go and Java clients](remote-clients.md) do this for their reference methods. An unknown or repeated profile fails before mutation. Never retry a write using another profile. The default synchronous experiment endpoint has different semantics.

Use an authenticated team API and worker with the same project, YAML and binary. Start with [the team setup](team.md). Use synthetic data, a loopback listener or HTTPS, and credentials supplied by the operator. Run the API and worker separately. Upgrade workers before enabling kit callers. A worker predating this protocol cannot resolve these jobs.

```sh
target/debug/contextplay serve --team team.yaml
target/debug/contextplay worker --team team.yaml
```

Each of the following paths is relative to `/v1/projects/studio`. Use the configured project name. In addition to the profile, send a bearer token and a new `Idempotency-Key` of 1–128 visible ASCII characters for each logical POST. A repeat of the same preview, submission or transition returns its committed response after access checks. Changing a body, selector or generation under the same key returns 409. `job-` is reserved for worker receipts.

| Request | Behavior |
| --- | --- |
| GET `plan-inputs` | Read approved entry and title references, current base revision, slot digest and available workflow build. |
| POST `plans` | Validate the [plan](kit-plans.md), reserve a private preview slot and return its ID, digest, UTC expiration and maximum calls. No model runs. |
| POST `experiments` | Supply only `plan_id` and `digest`. A 202 response means the job, charge allowance, receipt and outbox change committed together. |
| GET `experiments/{id}` | Read the initiating actor's job ID and state. The terminal success spelling is `completed`. |
| POST `experiments/{id}/cancel` | Send `{}`. Repeating cancellation of a cancelled job is harmless. Running attempts lose publication rights. Completed work stays terminal. |
| GET `experiments/{id}/events` | Follow state snapshots using SSE. Resume with the last `Last-Event-ID` value from the same job. The stream can coalesce intermediate states. |
| GET `channels/production` | Read a signed channel index. The strong ETag names the generation. A conditional read can return 304. |
| POST `channels/production/transitions` | Use the exact strong ETag and approved evidence. A stale generation returns 412. |

## Try the same edit both ways

This example uses the Python environment from the project setup and a trusted local team API. It reads the current project and slot identifiers instead of hardcoding the synthetic hashes in the examples.

```python
import os
from uuid import uuid4

import httpx

headers = {
    "Authorization": "Bearer " + os.environ["CONTEXTPLAY_TOKEN"],
    "X-ContextPlay-Contract": "kit-v1",
}
with httpx.Client(base_url="http://127.0.0.1:8417/v1/projects/studio/",
                  headers=headers, trust_env=False, timeout=30) as client:
    def post(path, data):
        result = client.post(path, json=data, headers={"Idempotency-Key": str(uuid4())})
        result.raise_for_status()
        assert result.headers["X-ContextPlay-Contract"] == "kit-v1"
        return result.json()

    refs = client.get("plan-inputs").raise_for_status().json()
    edit = {"binding": "slides/title", "slot": "instruction",
            "operation": "replace", "expected_digest": refs["expected_digest"],
            "value": "Write a short title."}
    for scope, source, calls in (
        ("prompt", {"typed_input_id": refs["typed_input_id"]}, 1),
        ("workflow", {"entry_id": refs["entry_id"], "build_digest": refs["build_digest"]}, 2),
    ):
        plan = post("plans", {"base": refs["base"], "edit": edit, "compare": False,
                              "max_calls": calls, "effect_policy": "inert",
                              "scope": scope, "input": source})
        job = post("experiments", {"plan_id": plan["id"], "digest": plan["digest"]})
        status = client.get("experiments/" + job["id"]).raise_for_status().json()
```

Reverse the two entries to run the full workflow first. In a seeded workspace, use `{"snapshot_id":"demo-title"}` for the prompt source to replay a saved capture. An absent or incompatible snapshot fails. The sample assumes one attempt per call. Raise the allowed calls to cover retries or both comparison arms when configured. A null workflow build means the operator must restore the measured worker before planning a workflow. An isolated prompt does not need that worker.

Preview and submit require replay and payload permissions. Discovery and status require viewer and payload permissions. The worker rechecks current grants, principal, release generation, plan digest, workflow build and deadline. The deadline applies before each arm and before commit. The normal `GET jobs/{id}` route without the kit header supplies the full report to authorized viewers. The project workspace and job results retain existing team visibility. Private plan references and actor-scoped kit status do not make completed reports private.

## Verify or change a channel

Use a separately pinned Ed25519 verification key and expected tenant and project. The detached `X-ContextPlay-Signature` is standard Base64 over the byte prefix `ContextPlay\0kit-channel\0v1\0` followed by RFC 8785 JSON for `[tenant,project,index]`. Each `\0` denotes a zero byte. The canonical index contains `channel`, `generation` and `manifest`. Verify the matching ETag `"generation-N"`. The signature authenticates an index, with no proof of freshness beyond the observed generation. Use an independently retained generation floor to detect replay. Runtime delivery still uses the separate expiring [signed lease](signing.md).

Only a publisher can request a transition. Obtain a tested revision digest and independently staged holdout evidence through the [team service](team.md). Send `operation` equal to `promote`, the exact revision as `manifest`, and `evidence_id`. Rollback requires `operation` equal to `rollback`, the immediately previous manifest and the evidence ID of the promotion being undone. Both operations require `If-Match` from the production index. Retrying an identical committed transition can return a historical receipt. Fetch the current index before proposing another move.

## Failures and verification

Errors contain `code`, `retryable`, `trace_id`, `detail` and `remedy`. Check the status and code. Refresh an expired plan instead of reusing it. A successful retry of an already committed submission returns the original queued receipt even after the job finishes. Check its status separately. A queue limit can return 429 with Retry-After.

The [API regression](../tests/kit-api.py) validates responses against the original OpenAPI schemas. It also tests overlapping submissions, cross-actor reads, grant withdrawal, cancellation, restart, signed conditional writes and deadlines that expire during an authority read, a transaction or the first comparison arm. Run `.venv/bin/python tests/kit-api.py` after building the workspace. See [generated client verification](kit-clients.md) for the live Go and Java checks.
