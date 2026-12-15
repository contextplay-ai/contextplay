# ContextPlay developer workflow

Use the CLI to experiment against the local registry or a running team service. The commands below use the same project API as the browser. The annotated [research assistant](../workflows/research.yaml) supplies the context, dependency graph, synthetic catalog and budgets. Read the [runtime field guide](runtime.md) when you need a different graph.

## Start a reproducible experiment

From the repository root, install dependencies once. The command examples use a shell with Python 3 on PATH. The service uses the worker in the project virtual environment.

```sh
uv sync --locked
cargo build --locked
export PATH="$PWD/target/debug:$PATH"
contextplay platform show
contextplay platform show research branches
```

By default commands share the SQLite registry with the browser. To use a remote service, set `CONTEXTPLAY_URL` and `CONTEXTPLAY_TOKEN` in the invoking process. Pass `--config FILE` before `platform` to use a different project. Use `--key KEY` to retry the same mutation after a transport interruption. Generate a new key for each new operation.

The next commands save a reusable override. A new revision does not move an environment pointer. The CLI reads JSON or YAML from a file, or from standard input when the filename is `-`. Success responses are JSON on stdout. A failed request returns an error on stderr and a nonzero status.

```sh
contextplay_field() {
  python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"
}
base="$(contextplay platform show research | contextplay_field default_version)"
draft="$(echo '{"analysis":{"analyze":{"system_prompt":"Separate observations from assumptions."}}}' |
  contextplay platform version research - --parent "$base" | contextplay_field id)"
contextplay platform diff research "$base" "$draft"
```

The changed path should be `/analysis/analyze/system_prompt`. The version's `context` is the complete override map. Its `effective_context` also includes inherited fields. A new version that omits a previous override restores that dimension's registered value.

## Inspect and run

```sh
echo '{"query":"battery storage"}' |
  contextplay platform plan research "$draft" --scope workflow --input - \
    --target analysis --call analyze --baseline "$base" --max-calls 16
```

Review the candidate and baseline previews. Copy the returned plan ID into `PLAN`. The plan is durable. Execution starts only after the following command.

```sh
contextplay platform run research "$PLAN"
```

Both arms start from the same query. The original and edited reports should differ at Analysis. Save the completed run ID as `BOUNDARY`. The following preview uses the frozen upstream outputs. A different query invalidates that boundary.

```sh
echo '{"query":"battery storage"}' |
  contextplay platform plan research "$draft" --scope prompt --input - \
    --target analysis --call analyze --boundary-run "$BOUNDARY" --max-calls 1
```

Use `--visit` with a named call to replay a repeated step in prompt scope. Visits start at one. A later visit needs a verified boundary for the same input and compatible earlier context. For example, this preview selects only the second source review and recovers the first review from the saved run.

```sh
echo '{"query":"battery storage"}' |
  contextplay platform plan research "$draft" --scope prompt --input - \
    --target source_review --call review --visit 2 --boundary-run "$BOUNDARY"
```

For the complete Analysis agent, change the scope to `agent` and allow two calls. For the path through Editing, use `downstream` with four calls. For a fresh workflow, omit the boundary. To experiment without a saved run, supply a temporary map of upstream values. The plan carries these inputs in both arms. They stay out of the version and cannot change the next workflow run.

```sh
printf '%s\n' '{"query":"battery storage"}' > query.json
contextplay platform plan research "$draft" --scope agent --target analysis \
  --input query.json --direct-upstream - <<'YAML'
research:
  finding: Some storage can defer demand.
  evidence: Synthetic study A.
source_review: Small synthetic sample.
YAML
```

Keep case-specific data separate from releases. Use synthetic data in this profile.

## Import from files and Git

```sh
contextplay platform import my_workflow.yaml --name 'Search quality'
contextplay platform import recipes/report.yaml --commit "$(git rev-parse HEAD)"
```

The first form reads a file. The second reads a committed blob in the current Git repository using its full commit ID and a repository-relative path. It ignores uncommitted edits. Neither command writes to Git. The manifest must have a new unique `id`. An imported workflow never becomes an operator-trusted model destination. Its recorded origin identifies the supplied source. Git origin metadata alone does not authenticate a publisher.

Use the optional `fragments` map at the top of the manifest for shared definitions. A reference occupies an entire value inside a call's context. Nested references are resolved before registration. User variables supplied at inference time are data and never enter the include resolver.

```yaml
fragments:
  writing_rule: State the evidence and qualify the conclusion.
  editorial_rule: {$include: writing_rule}
# In agents[].calls[].context
# system_prompt: {$include: editorial_rule}
```

The returned `lock.fragments` lists each fragment's digest and direct consumers. Follow `fragment/<name>` links to find transitive consumers. Missing names, ambiguous references, cycles, excessive nesting and oversized expansions fail registration. The pinned workflow hashes the resolved executable manifest using RFC 8785 and SHA-256. A source change requires a new registration or an explicit override, review and release. No update is inherited silently.

## Branch and merge

```sh
contextplay platform branch research notes "$base"
echo '{"analysis":{"analyze":{"memory":[]}}}' |
  contextplay platform version research - --branch notes --generation 1
contextplay platform show research branches notes
```

To merge another version into `notes`, send its ID as `source` with a common ancestor. Use the current generation of the receiving branch.

```sh
echo "{\"branch\":\"notes\",\"base\":\"$base\",\"source\":\"$draft\",\"expected_generation\":2,\"preview\":true}" |
  contextplay platform submit research merge -
```

Set `preview` to `false` only after checking the changes. Each dimension of a named agent and call is one conflict unit. An ordered list is one value. A different edit to the same dimension produces `CONFLICT` with the conflicting paths. A changed head produces `STALE_GENERATION`. Neither moves the branch. A successful merge stores both parent IDs and increments the branch generation once.

## Experiments and CI

For [governed releases](governance.md), select the authenticated team service and use separate credentials for each authorized actor. After creating a winning study, the assigned owner can run `contextplay platform submit research signoffs owner.yaml`. A project reviewer then submits `reviews` with the identical plan. Use `platform submit` with `exceptions`, `exception-decisions` or `followups` for their respective requests. Use `contextplay platform show research incidents` to inspect open incident IDs and fetch the full authenticated decision response for [checkpoint verification](governance-checkpoints.md).

Use the [API examples](platform-api.md) for complete dataset, matrix and review bodies. Save each split independently. The holdout stays outside the search grid. The winner has to pass the holdout before it can support a release.

```sh
contextplay platform dataset research development.yaml
contextplay platform dataset research holdout.yaml
contextplay platform experiment research matrix.yaml --optimize --check
contextplay platform show research experiments
contextplay platform submit research reviews review.yaml
contextplay platform submit research transitions stage.yaml
contextplay platform submit research resolve resolution.yaml
```

`--check` fails the process without a completed result and a release evidence digest. A successful study without a holdout still fails this CI gate. Use `--queue` on `run` or `experiment` with an authenticated [team worker](team.md) and follow `contextplay api jobs/JOB_ID`. A queued request cannot also perform a synchronous CI check.

## Automated reproduction

`node tests/platform-cli.mjs` uses an isolated Git repository, a separate SQLite database and one CLI process per action. It verifies the committed blob despite a dirty working copy, a second workflow with unrelated node names, an independent branch merge and conflicting edits, the four paired execution scopes, and both outcomes of the CI gate.
