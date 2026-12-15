# Shared component locks

A registered workflow may declare `component_ids` in its manifest. It maps
local names from `fragments` to distinct project component IDs. For example,
`component_ids: {headline: title-style}` assigns the local `headline` fragment
the project ID `title-style`. Another workflow can use that ID while retaining
its own immutable revision and branch history.

The registry resolves author-owned includes as before and omits
`component_ids` from the executable manifest. The executable manifest digest
is unchanged for the same resolved content. A mapped registration stores a
format 2 lock containing component revision digests, direct and transitive
binding uses, and reverse fragment dependencies. Existing unmapped
registrations retain format 1. A component revision digest includes the
project component ID and hashes of its source and transitive dependencies.
Changing a dependency changes the revision even when a consumer's own source
is unchanged.

Binding keys are `agent/call`. Dimension lists are sorted. An include that
supplies a whole context covers all context dimensions, including defaults.
A nested child used in one dimension of that context covers only that
dimension. Reverse graph edges connect fragments. The impact read separately
reports downstream agents reachable from affected calls.

## Inspect and revise

`GET /v1/projects/{project}/platform/components/{component}/impact` lists
visible registered workflows that lock the component. It returns dependency
names, revision digests and affected dimensions. Source text and values stay
in the authorized workflow. Results are sorted by workflow ID and capped at
one MiB. Mapped locks bound author-owned source traversal to 40 levels and
65,536 nodes. Object keys are limited to 256 bytes, including unused
fragments, with a one MiB total key budget. Include paths share a separate
one MiB budget and may name at most 4,096 occurrences. A proposal applies
these limits before comparing the replacement's include topology.
All fragment locks allow at most 24 fragments along a dependency chain and
40 levels in a resolved value. These limits apply to unused fragments and
composed contexts even when a dependency was expanded earlier.

The local workflow registration and component revision POST endpoints accept
JSON with unique keys throughout the request, including nested fragment
values. Integers must fit the interoperable range from −9,007,199,254,740,991
through 9,007,199,254,740,991. The local HTTP body limit is one MiB.

`POST /v1/projects/{project}/platform/workflows/{workflow}/component-revisions`
accepts a `component`, `expected_revision`, `branch`,
`expected_generation`, and boolean `preview`. Send exactly one of
`replacement` as a JSON value (including null) or `replacement_json` as a
string containing the JSON value. JSON text accepts up to two MiB, subject to
the endpoint's overall request limit. The parser rejects duplicate object
members and numbers outside the interoperable integer range. Both forms
normalize before computing a preview digest. Previews include `changes_json`,
a serialized copy of the exact `changes` array for editors that display JSON
without parsing it in the browser.

Inspect with `preview: true`, then send the same proposal
with `preview: false` and the returned `preview_digest` in
`expected_preview`. The service re-expands and validates the replacement
against the current branch. A save creates an immutable version and advances
only the selected draft branch. Use the regular review and release flow to
activate a version.

A replacement must preserve the existing include paths and targets and change
the effective context. It preserves edits in unrelated dimensions. An
explicit override in an affected dimension is a conflict. A branch head
produced by a component revision carries its component source provenance into
the next proposal. A manual version without that provenance uses the
registration's component declarations and may conflict with manual edits in
affected dimensions.

`GET /v1/projects/{project}/platform/workflows/{workflow}/component-states/{version}`
shows component revision metadata for a selected version. The `basis` is
`registration` when the version uses the registered declarations or
`component_revision` when the version has saved component provenance.
`overrides` lists component dimensions shadowed by explicit edits, keyed by
`agent/call`. It is empty when no declared dimension is shadowed. The
response omits override values. The original registration and all other
workflows keep their own pins. Component proposals make no production release
changes.

`GET /v1/projects/{project}/platform/workflows/{workflow}/component-sources/{version}/{component}`
returns `version`, `component`, `fragment`, `basis`, `revision` and
`source_json` for the selected version and component. The last field contains
the pinned, unexpanded fragment as JSON text, including any include references.
It omits other fragments and resolved context. Source reads require workflow
payload access in team mode. The state and impact endpoints remain metadata
reads. The local source response sends `Cache-Control: private, no-store`.

```sh
contextplay platform component-source WORKFLOW VERSION COMPONENT
contextplay platform component-revision WORKFLOW COMPONENT fragment.json \
  --replacement-json --branch BRANCH --generation 1 --revision REVISION
```
