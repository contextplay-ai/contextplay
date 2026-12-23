# ContextPlay changelog

## Unreleased

- The handbook teaches with step-by-step examples on real Claude and OpenAI models: one prompt, documents, one tool, several tools and a team of agents, each in LangGraph, LangChain, Deep Agents, Google ADK and CrewAI, and on Claude in plain Python and Node.js. The site navigation links to them, and the Learn quickstarts use the first level.
- The metadata launcher `scripts/observe.py` also counts CrewAI tool calls that enter through `BaseTool.run` or `Tool.run`. An agent on a current Claude or OpenAI model calls its tools that way.
- The local cell-loss benchmark establishes the witnessed receipt before warm traffic and withholds the reply until source loss. It preserves the batch key across confirmed backpressure retries and verifies the recovered release before switching traffic.
- The published handbook includes PNG screenshots from the handbook's `screenshots` directory and scales them to the page width.
- Slides Studio identifies a missing Topic before testing a title, focuses the field and links it to the error for assistive technology.
- The CLI keeps the status and text of an error response that is not JSON, such as a request body over the size limit. It prints `{"code":"HTTP_ERROR","message":"...","status":413}` instead of a generic `CLI_ERROR`.
- `config.yaml` rejects unknown keys in datasets and cases with `CONFIG_ERROR`. A misspelled `label` no longer drops the requirement silently. An out-of-range `platform.kit_max_plans` also reports `CONFIG_ERROR`.
- The Python and Node.js planner clients reject planner output that is not valid UTF-8.
- Node.js Lab capture follows the Python rules. Credential text, reasoning blocks, `thought` keys and oversized values fall back to metadata without a request hash, and events whose caller identity carries credential text are not delivered.
- The workbench sidebar uses one text size for its links and tools.
- The Rust renderer rejects an Ollama model name outside the local `model:tag` form, or one that names cloud routing, with `INVALID_INPUT`, as the SDKs already did. It also reports history errors in the same order as the SDKs. The planner sources changed, so refresh pending plans and worker attestations.
- `PlatformAuthority.watch` in the Python and Node.js SDKs rejects an invalid `renew_within` or `renewWithin` instead of retrying forever.
- The workflow playground shows a failure that follows a discarded draft or an observation import, and escapes generation numbers in release dialogs. Browser sign-in no longer reloads at once for a session longer than about 24 days, and shows its error screen when sign-in cannot restart.
- The workbench shows an error when a workflow fails to load at startup instead of staying on “Loading project…”. It keeps the workflow picker and the refresh button on screen, so you can retry or choose another workflow without reloading the page. Refresh is also offered when the workflow list does not load, and it retries the workflow you asked for. Keyboard focus returns to the control that started a load, or to the page content when that control is gone, and it stays on a sidebar link when the page is redrawn. Branch name and Case ID fields check their format in the browser again, by the server's rule, and state the rule beside the field. Shortened run IDs end on a clean boundary and usage deltas are rounded like the figures beside them.
- The workbench opens Import dataset for every workflow. It failed with “readJson is not defined” for all but the bundled research workflow. The example case starts from the workflow input, or from an empty input while that JSON is unfinished.
- Slides Studio lays out the Evaluations form in two columns below 1,340 px and in one column on phones, so the Dataset and Candidate lists no longer cover the controls beside them.
- The website landing page sets a Content-Security-Policy. Small text on the website and brand guide is at least 11 px, and the brand guide’s Index menu stays on screen on phones.
- The registered renderer rejects a provider `style` other than `standard`, `compact` or `detailed` with `INVALID_INPUT`, in Rust and in the Node.js SDK. The Python renderer and sidecar clients return `INVALID_INPUT` for a malformed tool or output JSON Schema instead of raising `PlannerUnavailable`.
- Node.js `Delivery` applies the Python delivery policy. It queues detached copies, rejects credential text, reasoning content, values that are not JSON and oversized events, falls back to metadata for exact events, and accepts optional event, queue and batch byte limits.
- Node.js `ProviderReplayVault.capture` rejects repeated editable pointers and repeated source identities before the native call.
- The Python and Node.js planner and sidecar clients reject a decision that repeats a JSON key at any depth.
- Capture in both SDKs detects credential text placed directly after a letter outside ASCII. Python also rejects credential field names that contain such letters.
- The Python and Node.js SDKs give the same verdict on credential text that has unusual whitespace or the letters outside ASCII that case-insensitive matching treats as `i`, `k` or `s`. Python now also detects `sk-` and `AIza` prefixes written with such letters. Node.js follows Python on whitespace: after `Bearer`, U+FEFF no longer counts as a space, and U+001C to U+001F and U+0085 no longer count as a token.
- The Python package ships a `py.typed` marker, so type checkers use its annotations.
- A registered workflow whose last call has several visits no longer fails with `MODEL_INCOMPLETE` when an earlier visit returns only proposed tools. The Python worker package changed, so refresh worker attestations.
- Python replay capture treats a stream that finishes cleanly without any chunk as a complete request that can be replayed.
- A source-grant denial seen only by a cached workflow read now invalidates earlier provisional approvals, as other registry reads already did.
- Each team member can hold up to 128 open job event streams per server process. Further requests return `429 JOB_STREAM_LIMIT` with `Retry-After`.
- Repeated identical access denials are recorded at most 60 times per minute per member and server process.
- Service objectives keep an export gap pending when a placement change blocks its first write.
- Static team tokens are compared in constant time.
- Team backups flush every object copy and the backup directory to disk before reporting success.
- A team restore that runs out of temporary space names the full directory and the setting to raise, and removes its partial objects directory.
- The interactive docs menu on small screens closes with Escape and returns focus to the Menu button.
- Evaluation requests reject unknown fields with `INVALID_INPUT`, so a misspelled `dataset_id` can no longer run against the holdout.
- Platform dataset, experiment, optimize, version, workflow registration, transition and resolve requests now reject unknown fields with `INVALID_INPUT` and name the allowed fields, so a misspelled `holdout`, `repeats` or `max_calls` can no longer be ignored. Studies already queued before an upgrade still run.
- Unknown top-level keys in `config.yaml` stop startup with a `CONFIG_ERROR` that names the key. Remove any stray keys before upgrading.
- `replay --dry-run` and `replays:plan` apply the same worker input limit as execution.
- `contextplay calls --run` returns every call of the run, in turn order, not only those among the 50 newest calls. A run ID with characters other than ASCII letters, digits and `-_:.@`, or one that is only `.` or `..`, is still searched among the 50 newest calls.
- `--remote` and `CONTEXTPLAY_URL` reject a URL with a path, query or fragment instead of ignoring it.
- The `workspace`, `calls`, `draft`, `version` and `case` commands and `replay` in `inspect`, `call`, `prompt` or `rebuild` mode no longer need the Python worker in `.venv`. Neither does `api` without a file, unless the endpoint starts with `platform/`.
- The local server without sign-in rejects requests whose `Host` is not `localhost` or a loopback address with `403 HOST_DENIED`. Reach it by one of those names.
- `contextplay serve` sends a Content-Security-Policy that limits the workbench to its own origin and the configured sign-in token endpoint. When the token endpoint is an IPv6 address, the policy allows any HTTPS host instead, because a policy cannot name an IPv6 address. The same applies to a host name with an underscore, a trailing dot or another character that browsers do not all accept in a policy.

- The website footer opens the ContextPlay brand guide, which illustrates how model context changes across replay scopes and includes a downloadable kit of logos, fonts and design tokens.

- The registered workflow workbench, Slides Studio and browser sign-in share the website’s colors, typography and animated Folded Replay mark. The violet C stays fixed as the lilac fold moves. Workflow maps highlight completed steps and honor the system’s reduced-motion setting.
- The Node.js SDK's npm package is `contextplay`, replacing the earlier `@contextplay/sdk` name. Its dispatch, planner, renderer and sidecar entry points use the same package name.
- Registry release automation verifies and attests artifacts before publishing through the protected crates.io, PyPI and npm environments.
- Update Rust dependencies and the reviewed graph pins. AES-GCM cursors and snapshots and CP01 challenges use fallible OS entropy while preserving their existing wire formats.

## 0.1.0

- Install the Python SDK, Node.js SDK, Rust planner and CLI separately. On Linux or macOS, `contextplay init` creates a local studio in an empty directory. Install the matching Python worker extra in its `.venv` before replay.
- The planner fingerprint now covers the packaged planner sources, manifest and resolved dependency lock. Refresh pending plans and worker attestations before upgrading a pilot.

- Team promotions recheck reviewer access. The console carries the reviewed generation through decisions and supports governed rollout, rollback, revocation and follow-up.
- Trusted workers use private scratch space, bounded output and process group cleanup. Reissue worker attestations and regenerate pending previews after updating. Metered local model evidence remains ineligible for release.
- Operators can enroll workflows dedicated to a single subject for scoped withdrawal. Shared workflows remain ineligible.
- Copy an individual workflow from any of the six example tracks and run it with installed dependencies. Use `python -m examples.runner TRACK LESSON` for the optional comparison lab. Handbook and example diagrams render as static SVG.
- Release verification now includes the extended suite, disposable container drills, a software inventory and signed artifact attestations.

- Clone recursively to include the handbook, examples and benchmark tools. The website and interactive docs share one GitHub Pages deployment.

- The `contextplay` npm package ships compiled JavaScript, declarations and license files. Development sources and tests remain in the repository.
- Slides Studio now wraps the release indicator on small screens when wider system fonts would push it past the viewport.
- ContextPlay and its community repositories use Apache 2.0. The packaged application and SDKs carry license and notice files. See the [repository guide](REPOSITORIES.md) for ownership and update instructions.
- Local SDK experiments now pin the chosen request and input before invoking application callbacks. Retained calls cannot start after an arm closes. An unhandled or suppressed provider failure prevents comparison from continuing. See [experiment isolation](https://github.com/contextplay-ai/contextplay-docs/blob/main/experiment-isolation.md).
- The ordinary Python SDK no longer installs LangGraph. Existing studio checkouts using `uv sync --locked` keep it. Applications that import the built-in worker should install the [worker extra](https://github.com/contextplay-ai/contextplay-docs/blob/main/python-install.md) before upgrading.
- [Optional native packages](https://github.com/contextplay-ai/contextplay-docs/blob/main/native-packages.md) provide a CPython stable ABI wheel and a Node-API module. Each target gets a compatibility catalog with SHA-256 digests.
- The Rust minimum toolchain is declared in the manifests. The planner build identity includes its manifest. Regenerate pending plan previews after updating the worker and refresh operator attestations for the new lockfile. Existing releases stay pinned.
- [Standalone replay](https://github.com/contextplay-ai/contextplay-examples/blob/main/replay.md) supports one registered two-step chain in each example family. The SDK-free files remain runnable directly.
