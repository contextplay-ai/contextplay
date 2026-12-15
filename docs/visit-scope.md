# Apply a draft to a single visit

The registered workflow playground and Slides Studio can both apply a draft on one visit of a repeated call. A **visit** identifies an occurrence of a binding. An **attempt** identifies a try within that occurrence. A retry keeps the visit number. The selected visit never changes which steps the workflow executes.

## Registered workflows

In the Research playground, choose **Source Review**, change **System prompt**, set **Visit** to 2 and choose **Selected visit only**. Leave comparison on **Candidate only**. Preview and execute **Run workflow**. The eight calls include two reviews. The first uses the open base version and the second uses the draft. Select the resulting workflow under **Scoped upstream input**. **Run prompt** now performs exactly one inference from the prior internal state. You can also start from a compatible older workflow and run the isolated prompt first.

A full workflow always starts from the entry. A later isolated visit needs a saved call boundary because earlier results form part of its input. A first call with all inputs available can run without any history.

The following commands create a detached candidate and two runs in the configured local project. They require the built CLI and jq. The body of `edit.json` is also the value of `edit_scope` for `POST platform/workflows/research/plans`.

```sh
export PATH="$PWD/target/debug:$PATH"
scratch=$(mktemp -d)
base=$(contextplay platform show research | jq -er .default_version)
echo '{"query":"battery storage"}' > "$scratch/input.json"
echo '{"source_review":{"review":{"system_prompt":"Check {{ entry.query }} before publication."}}}' > "$scratch/draft.json"
candidate=$(contextplay platform version research "$scratch/draft.json" --parent "$base" | jq -er .id)
jq -n --arg base "$base" '{base:$base,agent:"source_review",call:"review",visit:2}' > "$scratch/edit.json"
contextplay platform plan research "$candidate" --scope workflow \
  --input "$scratch/input.json" --edit-scope "$scratch/edit.json" > "$scratch/full.json"
jq '{estimated_calls,edit_scope,edit_evidence,diff}' "$scratch/full.json"
contextplay platform run research "$(jq -er .id "$scratch/full.json")" \
  --expected-plan-digest "$(jq -er .plan_digest "$scratch/full.json")" > "$scratch/result.json"
jq '.candidate.calls[] | select(.agent=="source_review") | {visit,targeted,request}' "$scratch/result.json"
contextplay platform plan research "$candidate" --scope prompt --target source_review --call review --visit 2 \
  --boundary-run "$(jq -er .id "$scratch/result.json")" --input "$scratch/input.json" \
  --edit-scope "$scratch/edit.json" > "$scratch/prompt.json"
contextplay platform run research "$(jq -er .id "$scratch/prompt.json")" \
  --expected-plan-digest "$(jq -er .plan_digest "$scratch/prompt.json")" | jq '{actual_calls,candidate:.candidate.output}'
```

* `visit` selects the occurrence to execute in prompt mode. `edit_scope` selects the occurrence to edit in any run mode. Its four required fields are `base`, `agent`, `call` and the one-based `visit`. Unknown keys or an occurrence outside the planned steps fail before inference.
* The base supplies all unselected calls. A candidate must change exactly the selected binding. The plan records the base digest, before and after binding digests, and changed dimensions. Any of the eleven dimensions can change. A saved version is a complete override map. Carry forward any overrides inherited from a nondefault base.
* Only explicit `--baseline "$base"` requests a second arm. The baseline must be that same base version. The baseline retains every original request. Neither arm updates a branch, environment or release. Edits may still affect later outputs through normal workflow data flow.
* A single-visit selection belongs to the run plan. Changing it requires another preview. A detached candidate remains an ordinary reusable version with edits at every visit when used without the selector. Studies, optimization and publishing do not accept a plan's `edit_scope`. A scoped replay cannot supply release evidence.
* Rust verifies the declared visit set, per-call dimension digests, normalized messages, model settings, tool declarations, prior outputs and tool results before accepting an arm. It reconstructs ordered message groups, checks dropped groups against the context window and computes ASCII retrieval scores. For non-ASCII text the pinned Python runtime supplies Unicode case-folded scores. Rust still verifies source content, membership, selection thresholds, rank order and retained messages. This consistency check cannot attest that an external provider actually processed a request.
* A saved boundary must come from a completed full run. Changing a contributing upstream context or an earlier visit causes `STALE_BOUNDARY`. A change to a later visit leaves earlier inputs reusable. Staged proposal IDs bind the scoped context. An inconsistent response fails the affected arm and cannot become a saved workflow boundary.

## Slides Studio

In **Test inputs** open **Routing controls**, set **Title visits** to 3 and apply the draft to **Title visit 2 only**. The workflow performs four inferences. The final layout uses visit 3. Selecting visit 4 instead reports `target_not_reached` and still shows the unedited layout. **Run this prompt** continues to execute one title call from its own input.

```sh
echo '{"brief":"Colors: contrast","audience":"artists","title_visits":3}' | \
  contextplay replay --mode workflow --entry - --target-visit 2
```

The equivalent field on the Slides preview and experiment body is `target_visit` (1 through 8). Omitting it applies the draft to all title visits. Use `calls --visit 2 --attempt 1` or the corresponding HTTP filters to inspect the saved attempt. See the [engine guide](engine.md) for the pre-dispatch retry policy.

## Verify

Run `node tests/platform-cli.mjs`, `node tests/queue.mjs`, `cargo test --locked --test tool-evidence --test engine`, `.venv/bin/python -m pytest -q sdk/python/tests/test_visit_edit.py` and `CONTEXTPLAY_WEBKIT=1 scripts/test-web.sh`. These use disposable data. The queue test restarts the service between admission and execution and checks the one-call prompt against the selected workflow transport.
