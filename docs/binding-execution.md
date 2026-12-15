# Execute a prompt by public binding name

Supply `binding` on a prompt plan or on a prompt experiment or optimization study. Use the name from the workflow's binding directory. Each registration begins with a canonical name such as `writer/title`. An approved rename adds a new public name for that same underlying call. The name is scoped to the authenticated tenant, project, and workflow.

Omit `target` and `call` when supplying `binding`. Explicit canonical selectors remain available. A public name selects one call and can be combined with `visit` to select one occurrence. For example, a plan with `{"scope":"prompt","binding":"article-title","visit":2}` and the usual candidate and input fields targets the second visit of the bound call.

## What approval pins

The plan digest covers `binding_resolution`, including the submitted name, directory generation, canonical agent and call, and any approved migration identity, activation, and sunset. The same resolution appears in the corresponding run or study record. Study dispatch and recovered evaluation pages also bind the resolved identity. The raw public name never replaces the canonical call in the render request or provider trace.

A retiring name can be used until its sunset. A plan for that name expires at the earliest of its ordinary approval lifetime, worker authorization, and sunset. A change in the approved directory generation, canonical pair, or reviewed migration makes prior work stale. Transitioning from active to deprecated at the approved activation time preserves the underlying identity and the original deadline.

## Queue and dispatch

Queued prompt work remains tied to the authorization present at admission. A study carries its binding resolution in the encrypted job payload. A run uses the resolution in its immutable preview. Workers verify the pinned resolution under current tenant and workflow authority before dispatch. Requests can use a successor name after its activation by preparing a fresh plan or study. A stale queued request does not switch to that successor.

With a named binding, the host verifies eligibility before starting each worker arm. Named plan arms also observe the approved plan expiry. A previously started arm keeps its canonical identity and can finish under the usual execution restrictions. The host refuses to start another arm once the authorization expires. Previously completed evidence remains readable under the existing project permissions.

## Archived calls

Archiving applies to the canonical agent and call and every public name that points to it. New prompt plans, including inferred first calls and visit-specific edits, cannot select an archived call. Agent and downstream plans cannot select a scope that executes one. These operations return HTTP 410 with `BINDING_ARCHIVED`. Queued work is checked at admission and again before worker execution.

An existing branch may keep its archived values while its other calls change. Edits, merge previews, and shared component proposals must preserve archived effective context. Creating a branch or detached version compares against the stable production version, or the registered default when production has no stable version. Copying an older, unadopted archived change into a new branch, study, or plan is rejected.

Full-workflow execution can still use a version already pinned as stable in an environment. New staging, canary allocation, and promotion must preserve archived calls relative to the destination's stable incumbent. Existing pins remain readable and subject to the usual monitoring and revocation rules. An authorized rollback can restore a previously approved stable version. Historical plans, results, and evidence remain readable under the existing permissions.

After an archive, an implicit custom environment cannot issue fresh pins. To revoke its default version, supply `pin_id` for an unexpired generation-zero stable pin for that version in the same environment. The usual emergency authorization still applies. The revocation blocks the environment and leaves it without a fallback.
