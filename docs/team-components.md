# Team component authoring

A registered workflow can map a local fragment name to a reusable project component ID in `manifest.component_ids`. The registration locks the fragment's revision and lists its affected bindings. Another workflow can map its own fragment to the same component ID while retaining its own revision and release.

Team workflow registration at `POST /v1/projects/{project}/platform/workflows` requires JSON with unique keys at every depth, including inside manifest fragments. Duplicate keys return HTTP 400 with `INVALID_INPUT` before the registration or its idempotency receipt is saved.

## Inspect component impact

Call `GET /v1/projects/{project}/platform/components/{component}/impact` with a member that has both `viewer` and `payload`. The response has `component`, `scope: "visible_workflows"`, and an `items` array. Each item identifies one workflow and reports its locked fragment revision, direct and transitive binding dimensions, and downstream agents. An unknown component and a component with no visible workflows both return an empty array.

Team mode scopes the lookup to the authenticated tenant. When live source grants are configured, the service resolves only workflow IDs granted to the member in the current region, including when checking configured catalog entries. Erased workflows are excluded. Each disclosed workflow receives a row in the existing `cp_access` catalog audit. The service rechecks the source grants, actor authorization, and signed placement after the audit writes. If the visibility set changed during the request, the response is denied and its audit writes roll back.

Call `GET /v1/projects/{project}/platform/workflows/{workflow}/component-states/{version}` to inspect the component revisions for one immutable workflow version. This endpoint also requires `viewer`, `payload`, and current source access.

Fetch one fragment with `GET /v1/projects/{project}/platform/workflows/{workflow}/component-sources/{version}/{component}`. It requires the same viewer, payload, and live source permissions as the component-state endpoint. The response identifies the version, component, fragment, basis, and revision and returns the fragment as JSON text in `source_json`. The basis is `registration` for the original source and `component_revision` for a saved component overlay. Reads use the resource audit, recheck actor authorization, grants, and placement before commit, and return `Cache-Control: private, no-store`.

## Preview and save a revision

Call `POST /v1/projects/{project}/platform/workflows/{workflow}/component-revisions` with `editor` and `payload`, a current source grant when configured, and an `Idempotency-Key`. Supply `component`, `expected_revision`, `branch`, `expected_generation`, and either a JSON value in `replacement` or JSON text in `replacement_json`. Both encodings use the same receipt fingerprint for the same value. Send `preview: true` and review the returned diff and `preview_digest` before saving.

Save with the same proposal, `preview: false`, and the reviewed digest in `expected_preview`. Use a new idempotency key for the save. Replaying an existing key rechecks the current source grant, actor authorization, and signed placement before returning its receipt. The digest is bound to the tenant, actor, workflow, branch head, and proposal. A shared component revision advances only the selected branch. Other workflows and active releases retain their current versions. Use the existing review and release workflow to publish the new version.

## Local verification

After building Rust, run `node tests/team-components.mjs` with PostgreSQL command-line tools and the locked Python environment available. The suite uses a disposable PostgreSQL cluster and verifies role gates, grant withdrawal during the audit transaction, tenant-bound preview digests, branch saves, component-state reads, hidden catalog entries, erasure, single-fragment reads and their audit, and a cached revision whose placement expires during a grant read. Set `CONTEXTPLAY_COMPONENT_BROWSER=1` to run the optional authenticated Playwright checks against the same fixture.
