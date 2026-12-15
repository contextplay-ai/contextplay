# Execute approved native LangGraph runs

The Python SDK can start a disposable execution of a trusted LangGraph suffix or root workflow. LangGraph runs the actual downstream nodes, conditional edges, reducers, joins and dynamic human interrupts. Use a suffix for an approved pre-node checkpoint and a root workflow for a fresh entry input. Native registrations are local Python objects owned by the integration. The portable manifest runner and metadata observers retain their own contracts.

```mermaid
flowchart LR
    A[Allowlisted checkpoint state] --> C[Isolated native thread]
    B[Validated entry input] --> C
    C --> D[Graph and child tasks under one pin]
    D --> E[Return selected state and proposals]
    D --> F[Pause with checkpoint, reason and expiry]
    F --> G[Authorize exact responses]
    G --> H[Reauthorize and consume approval]
    H --> D
```

## Register a trusted graph

Provide a factory returning an uncompiled `StateGraph` with `ForkIO` as its runtime context schema. Register a revision tied to the application build. For a suffix, also register the node, its predecessor, the checkpoint fields it can read and the subset it can replace. Include fields used by predecessor routing. Allowlist the state fields returned to callers.

```python
from contextplay.integrations.langgraph_fork import (
    ForkApprovalPolicy,
    ForkAuthorization,
    ForkEntry,
    ForkPermissions,
    ReadFixture,
    RegisteredFork,
)

async def authorize(request: ForkAuthorization) -> bool:
    return await application_authz(
        actor=request.actor,
        action=request.action,
        run=request.pause.run,
        response_digest=request.response_digest,
    )

registration = RegisteredFork(
    build_replay_graph,
    revision="research-build-1",
    entries=(ForkEntry(
        node="analyze",
        after="gather",
        reads=frozenset({"query", "route"}),
        edits=frozenset({"route"}),
    ),),
    outputs=frozenset({"analysis", "report"}),
    approval=ForkApprovalPolicy(authorize, ttl_seconds=300),
    authority=platform_authority,
    child_permissions={
        ("review",): ForkPermissions(
            reads=frozenset({"catalog"}),
            effects=frozenset({"report"}),
        ),
    },
)
```

Here `platform_authority` is the application's existing `PlatformAuthority`, configured with a trusted signing key and tenant, project, workflow, environment and cohort. It selects a verified cached release at creation. An application can pass an already verified, forwarded release envelope to `fork()` or `workflow()` for the authority to check again. Native calls have no implicit network access to a release service. The live session retains its compiled graph and the selected signed release envelope throughout nested work and interruption. New releases affect new runs. Expiry, revocation, erasure and signer retirement can deny the next operation on an existing run. Nodes can read the immutable run identity and selected release through `runtime.context.run` and `runtime.context.pin`. A child calling the authority from its native execution context inherits the same release. See the [signing guide](signing.md).

An optional `ForkApprovalPolicy` protects offline synthetic runs too. Registrations with `PlatformAuthority` require it. The host authenticates the actor before calling the SDK and uses its authorization callback to check the actor, scope, checkpoint provenance, read versions and current source grants. Configure the approval lifetime in host settings. The SDK accepts 1 through 86400 seconds, with a default of 300.

## Start from a checkpoint or the root input

A root checkpoint can be exported when the approved entry is its only scheduled node. The caller supplies the exact thread and checkpoint IDs, along with authoritative versions for the allowed state fields. The SDK reads those fields with the LangGraph state API and exports canonical JSON with a digest. It rechecks the exact read-version map and state digest before creating the fork. The host authorizes the source checkpoint and supplies the current read versions.

```python
snapshot = await registration.export_checkpoint(
    existing_compiled_graph,
    thread_id=approved_thread,
    checkpoint_id=approved_checkpoint,
    node="analyze",
    versions={"query": "entry-v1", "route": "selection-v2"},
)
fixtures = {
    "catalog": ReadFixture("v1", {"query": "wind"}, "Synthetic evidence"),
}
candidate = await registration.fork(
    snapshot,
    versions=trusted_current_versions,
    edits={"route": "review"},
    fixtures=fixtures,
    arm="candidate",
)
control = registration.workflow({"query": "wind"}, fixtures=fixtures, arm="control")
```

Each run owns a fresh `MemorySaver` and thread. For a suffix, the SDK seeds selected state through the predecessor's native writers, checks that the saved fields match exactly and verifies that the registered entry is the only scheduled node. Saved reducer aggregates are restored as materialized values. Downstream node updates go through the pinned native reducer. A predecessor's routing function can run during the seed. The predecessor's node body stays outside the suffix. Root runs validate entry input against the declared graph input schema and start at the graph's normal entry. The source thread is read-only and its human answers and pending writes stay with it.

The suffix rejects a downstream dependency on an omitted predecessor. A fork can rerun both branches of an included fan-out and join. It needs the original synchronization state or a wider boundary to handle an omitted branch. Registered native subgraphs use LangGraph's inherited, per-invocation checkpointing. The SDK rejects discoverable child graphs with a private checkpointer, store, cache or static breakpoints. Root snapshot export, dynamic interrupts and multi-node downstream super-steps are supported. Keep subgraphs declared as graph nodes so they can be discovered and their permission paths checked.

## Approve and resume a pause

```python
async with candidate as run:
    result = await run.run()
    while result.status == "paused":
        pause = result.pause
        assert pause is not None
        actor, answers = await collect_authenticated_responses(pause, result.interrupts)
        approval = await run.approve(pause, answers, actor=actor)
        result = await run.resume(answers, approval=approval)
```

A dynamic interrupt yields the native prompt map and, with an approval policy, an expiring challenge containing the isolated checkpoint reference and a `human_interrupt` reason. An approval covers the exact challenge and canonical answer map for that run, scope and arm. The host policy runs when issuing the approval and again just before resumption. The SDK checks that the checkpoint and pending interrupts still match and consumes the approval before dispatch. One of two concurrent submissions can advance the graph. Each new pause needs a fresh challenge and explicit answers.

Use `await run.renew_pause(pause, actor=actor)` to reauthorize the currently paused checkpoint and obtain a new challenge after expiry. It invalidates any old token. Show the challenge and prompts again and collect approval for the new challenge. A retired or expired release pin cannot be refreshed to another release within the same native run. For earlier offline registrations without an authority or approval policy, `resume(answers)` continues to accept the exact current native interrupt IDs.

LangGraph can restart the interrupted node from its beginning. Keep interrupt order stable and rely on the fixture and staged-effect ports for replay-safe IO. Each invocation has a graph super-step budget from `recursion_limit`, a native task-event limit of 4096, and the run has a `resume_limit`. The default for the configurable budgets is 20 each. `ForkResult.events` reports native task starts, pauses and completions, including the graph path and native task ID. `custom_chunks` counts observed custom stream parts without returning their contents. The graph yields a fresh execution task ID for a repeated visit. Reentry after a pause can keep the task ID.

## Fixture and effect policy

Replay nodes obtain external read data through `runtime.context.read(name, version, arguments)`. Fixture lookup requires an exact name, version and canonical argument match. A miss raises an error. Child paths need explicit grants for allowed read and effect names at each ancestor path. The root uses the fixtures supplied for that run.

Use `runtime.context.stage(name, arguments)` to propose an effect. The SDK drops proposals from interrupted or failed attempts and retains proposals from the successful native task. Child proposals become visible when the enclosing native graph task completes. During reentry a node can restage a proposal before a later interrupt without publishing it twice. Stage writes that require a positive human decision only after checking the returned answer. Effects remain data. Fixture inputs, selected state, human responses and outputs are bounded canonical JSON.

Replay nodes, routers, reducers and the factory are trusted application code. Keep credentials and production connections in the separate application and use replay-specific registrations. The in-process adapter cannot restrict ordinary Python filesystem or network calls from that trusted code. Closing a live session deletes its root and child checkpoints, approvals and buffers. LangGraph releases execution resources while waiting for a human. Live sessions use disposable memory by default.

## Transfer an approved pause to another process

Set up an explicit host vault to persist recoverable pause data. Load trusted YAML at application startup and set the named environment variable to a base64-encoded 32-byte key. Use an operator-owned directory and keep the key and database separate from team signing or snapshot credentials. The vault defaults to disabled, and the normal offline setup needs neither a vault nor a key.

```yaml
enabled: true
database: ./private/native-pauses.sqlite3  # Relative to this host settings file.
encryption_key_env: CONTEXTPLAY_NATIVE_PAUSE_KEY
max_payload_bytes: 4194304                 # Maximum plaintext handoff size.
```

```python
from contextplay.integrations.fork_store import ForkStore, ForkStoreConfig
from contextplay.integrations.langgraph_fork import ForkDurability

vault = await ForkStore.open(ForkStoreConfig.load("native-pauses.yaml"))
durability = ForkDurability(
    store=vault,
    tenant="team-a",
    project="research",
    workflow="report",
    policy_revision="research-source-policy-3",
)
```

Pass `durability=durability` and `approval=ForkApprovalPolicy(authorize)` to the registration. For signed runs, match the vault tenant, project, and workflow to the authority. In every worker, select the same immutable application build and approval policy. The registered revision identifies factory code, routers, reducers, captured values and build configuration. The SDK also checks graph topology and channel types, package versions, entries, output fields, permissions and budgets. The [host recovery guide](native-recovery.md) covers verifying the selected build and provisioning an optional independent claims ledger.

```python
ticket = await run.suspend(result.pause, actor=authenticated_actor)
await save_ticket_to_trusted_host_storage(ticket)

# After a restart, use the same registration, vault and current source approvals.
async with await registration.restore(
    ticket,
    actor=authenticated_actor,
    arm="candidate",
    fixtures=current_approved_fixtures,
    versions=current_read_versions,  # Omit for a root run.
) as restored:
    result = await restored.paused_result()
    answers = await collect_authenticated_answers(result.pause, result.interrupts)
    approval = await restored.approve(result.pause, answers, actor=authenticated_actor)
    result = await restored.resume(answers, approval=approval)
```

The host policy must explicitly authorize `suspend` and `restore` in addition to `approve`, `resume` and `renew`. Check the authenticated principal, arm, checkpoint provenance, source read versions, fixture evidence and current source grants. Both transfer actions may call the policy twice to check for changes during storage operations. For signed runs, keep the receiving authority current with authenticated invalidations and trusted signing keys before restoring. A newer release may coexist with the saved pin. A revoked, erased, retired or expired pin blocks activation. The host authorizes access whenever it displays prompts to a human.

The encrypted record contains the checkpoint lineage and pending writes of the root and its native children, selected input, the signed pin, staged proposals, and the remaining resume budget. Restore requires the same currently approved fixture names, versions, arguments and results. Persist the ticket in trusted host storage independently of the vault. Its handle, digest and expiry are the inputs to a single-use claim. The resumed challenge has a fresh ID, the same native interrupt IDs and checkpoint, and the original expiry. Obtain a new explicit approval. Historical stream events are scoped to the dispatch that emitted them.

Suspension retires the live copy when saving starts. A cancellation or process loss around a commit can lose the transfer if the ticket never reaches the host. Restoration consumes the ticket before handing out a live session. Cancellation, denial after a claim, or a crash during resumed work can require starting a new experiment. Single-use enforcement covers processes sharing the current vault. For restoration from an older vault backup, provision the independent claims ledger and keep it current across backup restores. Purge expired vault records with `ForkStore.purge_expired()`. Staged effects stay proposals throughout the transfer.

## Verification

The locked LangGraph tests exercise a native reducer join, repeated visits, partial stream metadata, a nested dynamic pause, a release change followed by resumed child execution, retry cleanup, wrong tool arguments, fresh and stale approvals, concurrent resumes, expiry, revocation and an unchanged production thread.

```sh
uv run --locked pytest -q sdk/python/tests/test_fork.py sdk/python/tests/test_fork_resume.py
uv run --locked pytest -q sdk/python/tests/test_fork_durable.py
```

The implementation uses the [LangGraph time-travel API](https://docs.langchain.com/oss/python/langgraph/use-time-travel), [dynamic interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts), [native subgraph persistence](https://docs.langchain.com/oss/python/langgraph/use-subgraphs) and [task streams](https://docs.langchain.com/oss/python/langgraph/streaming#tasks).
