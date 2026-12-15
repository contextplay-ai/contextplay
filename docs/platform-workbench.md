# ContextPlay workbench

Open the server root to work with registered workflows. Open [Slides Studio](http://127.0.0.1:8417/slides.html) at `/slides.html` for the original slide replay workflow. Both pages call the same project-scoped API as the CLI. The shipped local configuration uses the `studio` project, the synthetic Research assistant and offline model profiles.

## Find and edit a model call

The graph shows the declared dependencies from the registered manifest. Research and Source Review both feed Analysis. Click an agent and choose a call in the context editor. Repeated invocations have a stable call binding and a separate visit number. A draft changes the chosen binding wherever that binding runs. The **Latest run path** shows calls observed during an execution. **Integration observations** shows imported metadata graphs independently, with correlation state, provider attempts and missing parents. Import versioned observation batches as JSON. The metadata graph has no request bodies or replay authority.

The editor exposes the eleven context dimensions.

| Field | Controls |
| --- | --- |
| System prompt | Instruction text |
| User prompt | Template text, rendered using the approved input values |
| Few-shot | Ordered user and assistant examples |
| Retrieval | Query template, top K, minimum score, versioned document and chunk records |
| Memory | Versioned key and text records |
| Tools | Tool names, descriptions and JSON argument schemas |
| History | Ordered roles, content parts and optional name and tool call ID |
| Model | Registered profile, temperature, top P, seed and output token limit |
| Upstream | JSON object keyed by declared predecessor |
| Output schema | Draft 2020-12 JSON Schema or `null` |
| Context window | Maximum token estimate, overflow behavior and optional-source drop order |

Use **Reset field** to restore the inherited manifest value. Use **Save version** to persist the draft. From the default `main` branch, the save dialog offers that branch or a detached revision. Running an unsaved draft creates a detached immutable version so the plan can identify its exact context. Explicit saves advance a branch only when its expected generation matches. On **Versions**, open a detached version, switch to a branch, compare revisions or preview a three-way merge with a source version and common ancestor. A conflicting slot appears in the service error without advancing the branch.

## Inspect shared prompts

Open **Versions → Shared components** to see the active branch and registered consumers. **Import example** prepares a separate synthetic headline workflow. Choose **Register workflow** to create it. Inspect an instruction, preview its effects and save only the chosen branch. A successful save opens the affected field in Playground. [The walkthrough](components.md#edit-in-the-workbench) covers structured fragments, stale edits and branch conflicts. In team mode inspection needs viewer and payload access. Saving also requires editor access.

## Choose one execution scope

1. For an initial isolated example, select Analysis and its Analyze call. Under **Scoped upstream input**, choose **Synthetic Analysis sample**, then edit the system prompt and choose **Run prompt**. The sample fills the declared upstream dependencies as temporary inputs on the plan.
2. To run the selected agent with its own turns, choose **Run agent**. Use **Run downstream** to test the same edit through reachable descendants. Choose **Run workflow** to start fresh from the entry query. The research fixture supports the queries `battery storage`, `grid storage` and `heat pumps`.
3. To use verified prior outputs, first execute a complete workflow. In **Runs**, open it and choose **Use as boundary**. The workbench restores the matching input. The service checks the input digest, upstream versions and dependency changes. Isolating a later call or visit can require verified prior call inputs. Use **Direct upstream outputs** when you want to supply your own JSON predecessor values for an eligible scope.
4. Optionally select a baseline version. **Review execution plan** displays the candidate, comparison, input, context diff, execution boundary and model-call reservation. Confirm to execute. In authenticated team mode an operator can also queue a reviewed run on the configured worker.
5. Open the result to inspect the exact ordered messages, complete assembled request, provider transport where captured, requested and observed model, consumed reads, retrieval ranks, context drops and output. Compare against the newly executed baseline or use **Runs → Compare runs** for two persisted records. Proposed effects remain staged.

Open **Content part provenance** within a model call to inspect the source dimension and key, role, message and part indices, estimate, digest, revision and transformation. The inspector includes dropped parts and their selection reason. A dropped part has no final message index. The panel shows metadata in pre-trim order and pages large reports. Older runs with no part-level evidence still show their recorded message and group provenance.

Candidate-only is the default. A model call, agent, downstream execution and full workflow use four different service scopes.

From **Runs**, open the candidate or baseline arm and use **Edit source** next to an ordered message. The workbench opens the recorded arm's immutable version at that message's agent, call and context field. If you have unsaved changes, you can cancel and return to the run, or confirm switching to the recorded version. Opening a source provides an editable draft with the recorded context as its base.

## Register workflows, datasets and experiments

**Import workflow** accepts pasted JSON or a JSON file with a registered workflow manifest. The dialog includes a complete small Summarize workflow. Selecting a file clears the previous example. Registration stays disabled until the file validates or you enter a replacement manifest. Duplicate keys and integers outside the safe range are rejected. Leave its manifest ID unchanged for a first import or choose a unique manifest ID for subsequent registrations. Model profiles, graph dependencies, schemas and fixtures are validated by the runtime. Supply a commit hash and relative path in **Git source** to attach source provenance to the imported manifest.

**Datasets → Import dataset** accepts an array of cases or a JSON file with `name`, `split` and `cases`. For example:

```json
{
  "name": "Research development",
  "split": "development",
  "cases": [
    {
      "id": "battery",
      "input": {"query": "battery storage"},
      "checks": [{"path": "/report", "contains": "battery storage"}]
    }
  ]
}
```

Checks use JSON Pointer paths with `equals`, `contains` or `exists`. A separate holdout might use `grid storage` and an independent case ID. Holdout bodies are omitted from the catalog response. The server validates split independence.

For a completed full workflow, choose **Runs → Inspect → Save regression case**. Review the recorded input, name the development dataset and enter your expected output checks. The case references that run so scoped studies can use its verified predecessor state, and full workflow studies can start from the original entry input.

Choose **Run experiment** or **Optimize** in the playground to open a study with the selected agent, call and field. Unsaved draft edits fill the search values and are included in the other dimensions by default. If no ranking dataset exists, **Create dataset** seeds a case with the current playground input and returns to the same study when saved. Complete case sources are required for scoped execution. Add `run` for a matching recorded workflow, or `direct_upstream` for approved predecessor outputs. For input-only cases use the full workflow scope.

**Experiments → New matrix** crosses the values in each selected context path. A path such as `/analysis/analyze/system_prompt` selects one dimension of one call. Each JSON array element replaces the complete field value. Choose the ranking dataset, optional selection and holdout sets, scope, repeats and model-call budget. Include the open draft to carry its other context overrides into each variant.

**Optimize** runs a bounded search across specified values and ranks eligible proposals by configured objectives. Add quality, latency, tokens and cost in the order used to break Pareto ties. A cutoff is a minimum for a maximized metric and a maximum for a minimized metric. Inspect the paired deltas, uncertainty, failed trials, finalist and available evidence. The paired quality panel shows the number of independent source groups, scored cases, the one-sided 95% lower bound, and the configured release floor when enabled. If the bound cannot be computed, the panel shows the reason. Holdout results display aggregate counts only. Release decision messages explain when a configured floor blocks review. A winner can be opened in the playground as an immutable version. Authenticated team mode can queue matrix and optimization jobs on its leased worker.

**Release decision** shows the service's eligibility status and its reasons, including a missing independent holdout or a failed quality gate. Use **Releases** to record approval and move an eligible candidate.

## Review and release

A study can produce release evidence when it evaluates an eligible full workflow on an independent holdout. On **Releases**, select the experiment and record an approval for staging. Stage the exact reviewed candidate. Record a separate production review to promote or canary the staged candidate and evidence. **Resolve pin** shows what a new scoped run would receive for the environment and optional cohort key. **Roll back** uses the current environment generation and a previously published stable version. The audit log records state changes. Configured monitored canaries show their control and canary records. **Revoke version** accepts an explicit version and reason, advances generation and gives the service authority to reject runtime leases for that version. Team permissions, distinct reviewer requirements, expiry and stale generations are enforced by the service.

For operator and integration details see [the API guide](api.md), [platform architecture](platform-architecture.md) and [team pilot](team.md).

## Monitor project operations

Open **Operations** with a team credential that has the `operator` role. The page reads project-wide job counts, oldest queued job age, lease recoveries, capture coverage and release activity. Framework rows report recorded events and their complete and incomplete statuses. A count of zero is an observed value. **Unmeasured** means the service has no value for the metric. Use **Refresh metrics** after running a worker or changing the project.

Credentials with catalog access and without payload access can browse **Workflow metadata**, including allowed branches, environment activity and observed lineage. Changing credentials clears the previous workspace and dialog. A queued run continues on the team worker after **Close progress** ends polling in this tab. Reconnect with a credential authorized to read the resulting run to inspect it.

## Verify locally

Build the Rust binary and create the project Python environment per the root README. Run `scripts/test-web.sh` against a disposable workspace. The suite exercises Slides Studio and the platform, including 320, 768 and 1440 CSS pixel layouts, isolated and full runs, context provenance, versioning, import, experiments and release transitions. Install Chromium for the main tests. Set `CONTEXTPLAY_WEBKIT=1` with WebKit installed for the additional responsive pass.
