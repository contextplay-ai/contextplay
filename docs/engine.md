# Local execution engine

The studio owns one synthetic slide application. Rust loads the annotated [studio configuration](../config.yaml), opens the SQLite registry, pins a bundle, and computes a replay plan. The SDK worker invokes the registered LangGraph application for full workflow, node, and branch runs. Each arm gets a separate process and graph thread. The worker uses a typed `StateGraph`, conditional routes, and an in-memory checkpointer discarded at the end of the arm. [Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api), [persistence](https://docs.langchain.com/oss/python/langgraph/persistence)

```mermaid
flowchart LR
    A[Brief and audience] --> B[Outline]
    B --> C[Title]
    B -->|Skip title| E[Target not reached]
    C -->|Another visit| C
    C --> D[Layout]
```

| Scope | Inputs | Result |
| --- | --- | --- |
| Inspect | Saved invocation | Recorded fields and fidelity, zero inferences. The seed lists only the inputs actually used, even if the brief provides an omitted audience |
| Call | Saved request with a verified instruction slot, or explicit title inputs | One title, no graph |
| Prompt | Saved call or explicit title inputs | One title. An audience edit reconstructs and verifies the original render first |
| Rebuild | Saved request and matching source values | One title from the newly rendered context |
| Node | Approved title inputs and matching saved request | Runs the native title node and returns text |
| Branch | Approved title inputs and matching saved request | Runs the native title node and downstream layout |
| Workflow | Fresh brief and audience | Runs the native outline, conditional title visits and layout |

Workflow may use the configured demonstration entry. Prompt, call, rebuild, node, branch and inspect may select the seeded invocation by leaving the invocation ID unset. Direct prompt and call input is shaped as `{"topic":"Colors","audience":"artists"}`. The fixture admits one through eight title visits and allows the title to be skipped. Workers apply the override on each title visit by default. With workflow scope, `target_visit` selects one occurrence of the `slides/title` path. The ordered title loop defines occurrences independently of elapsed time. Other visits use the baseline recipe from the pinned plan.

Each arm reports `visits` and `target_attempts` for the selected binding and visit filter. The call list includes each matching attempt and its `path`, `visit`, `turn`, `attempt`, `targeted` and actual recipe `release`. The configured layout uses the title from the last visit, even when an earlier visit received the edit. An absent selection yields `target_not_reached`, retains the workflow result and provides zero evidence that the edit ran. With comparison enabled, two separate arms show the first changed step from dispatched calls. A saved title call reconstructs from its own recipe and sources.

Plans show changed JSON pointers, pin and candidate digests, request fidelity, maximum dispatches in `inferences`, total attempt ceiling in `max_attempts` and the per-worker timeout. Pass the returned `plan_digest` as `expected_plan_digest` when starting the experiment to reject a changed release generation, input, edit, visit or attempt ceiling. The default profile uses an offline fixture with zero tools or writes. Native execution uses bounded stdin/stdout, a clean environment and a configured executable. Rust verifies the trace, per-visit recipes, attempt sequences, provider responses, model counts and deterministic final result.

`worker.slides_max_attempts` defaults to one and allows up to three attempts per native visit. The worker retries only a typed local provider failure known to occur before dispatch. It reuses the rendered request within the same visit and applies bounded jitter under the worker deadline. Completed runs include preceding pre-dispatch errors as inspectable `dispatch: not_dispatched` records. They are ineligible for prompt replay and cases. A timeout with an unknown dispatch outcome or an exhausted attempt limit ends the run. Isolated prompt and call scopes retain one inference per arm. [LangGraph fault tolerance](https://docs.langchain.com/oss/python/langgraph/fault-tolerance#retry-boundaries-and-idempotency)

The SDK capture endpoint accepts versioned event batches and deduplicates by project and event ID. Reusing an ID with different content rejects the entire batch. Metadata-only observations can be inspected without a release or request digest. Exact captures admit the registered synthetic provider payload and matching hash. Call replay checks the verified source slot. Context and native scopes additionally need source values that reconstruct the original request. Rust digests shared synthetic request and bundle schemas with ASCII field names and strings, integers, arrays, booleans and null. SDK canonical JSON helpers also support broader JSON domains.

Saved drafts record the base revision. Publishing a version makes the exact bundle addressable by digest. A title capture can become a labeled development case, producing a new immutable dataset version. Assessments check layout, topic retention, audience retention, and any exact title label. The bounded search ranks the approved instruction and audience grid using development fixtures. Its winning bundle remains a proposal.

The local release endpoint moves one production channel with a generation check. Promotion requires a saved version and all current holdout cases to pass. Submitted evaluation evidence must match the incumbent generation and revision, candidate, dataset digest, and grading policy. When evidence is omitted the local engine evaluates the holdout itself. The compare-and-swap and audit write share a SQLite transaction. Rollback restores the immediately preceding revision with a new generation. The local registry is intended for a loopback development process with synthetic data.

Run the engine integration suite after installing the Python SDK environment described in the project README.

```sh
cargo test --test engine
```
