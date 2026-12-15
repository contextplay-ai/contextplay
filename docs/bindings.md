# Governed public binding names

Each registered agent and call initially has its canonical `agent/call` as
a public name. A governed team can rename that public name without changing
either canonical identifier. New names are single identifiers scoped to one
tenant, project and workflow. Historical execution records and explicit
canonical target and call selectors keep their existing meaning.

In the workbench, open **Versions → Binding directory** to inspect names,
status, UTC boundaries and the current generation for the selected workflow.
An authorized editor can open **Propose a binding rename**, enter the new
name, reason, activation and sunset, then submit. Use **Inspect proposal**
to review the canonical call, proposal digest, schedule and prior decisions.
Available review controls reflect the signed-in workflow authority. The
service rechecks permissions and generation when it saves a proposal or
decision. If the generation changed, refresh and review the current
directory before trying again. These operations leave the open context
draft and branch selection in place. UTC times beyond the browser's calendar
range are shown as exact Unix seconds. A failed authorization or placement
check clears the displayed directory, proposal details and review controls.
This also applies when **Refresh workspace** encounters the failure while
refreshing another resource for the open workflow.

In the Playground, **Public name for Run prompt** selects a current name for
the open model call. The default uses the selected canonical agent and call.
Agent, downstream and workflow runs keep their existing selection rules.

## Archive a binding

When the team operator enables `governance.binding_archives`, Versions offers
**Propose a binding archive** to authorized editors. Select an active public
name and explain why its call should be archived. Inspect the proposal and
approve or reject it through the same independent binding-owner and reviewer
flow as a rename.

Post to `binding-archives` under the workflow with `name`, `reason` and
`expected_generation`. Submit decisions to `binding-decisions` using the
archive proposal ID and digest. The second current approval archives the
call and all its public names immediately and advances the directory
generation. Archiving waits until an overlapping rename window has closed.

Previously retired names retain their retired label. The directory shows
other names as archived, and all associated names remain reserved
permanently. Archived calls are unavailable for new adoption. Their
historical versions, traces, release records and approval evidence remain
inspectable through their existing access controls.

## Directory and migration

`GET /v1/projects/{project}/platform/workflows/{workflow}/bindings` returns the
workflow's directory, its generation and public names. The directory starts
at generation 1. Entry metadata gives the canonical target and call, status
and any scheduled sunset. Name lookup uses service UTC.

| Time | Old name | New name |
| --- | --- | --- |
| Before activation | Active, with the scheduled sunset | Reserved |
| From activation until sunset | Deprecated and accepted | Active |
| At and after sunset | Retired and permanently reserved | Active |

A subsequent migration for the same binding can start once the preceding
coexistence window closes. Each accepted name points directly to its original
canonical call. An already active directory survives a legitimate governance
policy rotation. An older or absent governance authority cannot resolve a
managed name.

## Propose and approve

Post to `binding-renames` under the workflow with `name`, `new_name`,
`reason`, `expected_generation`, `activate_at` and `sunset_at`. Use integer
Unix seconds for both boundaries. Activation must be in the future and sunset
must follow activation. Submit a fresh proposal if the generation changes or
its review window closes. The first proposal response includes its ID and
`proposal_digest`. Proposals alone do not reserve names.

Post to `binding-decisions` with `proposal`, `proposal_digest`, `duty` and
`decision`. The two duties are `binding_owner` and `reviewer`, held by two
different authorized people who are independent of the proposing editor.
Each decision can approve or reject. Either seat can reject a pending
proposal. The first approver can withdraw their pending approval with a
rejection, which closes the proposal. Only the second independent approval
installs the schedule and advances the generation. A pending approval must
remain current under the live roster, the original policy and the proposal
deadline, which ends at activation or the configured review lifetime,
whichever comes first.

Use a distinct idempotency key for each intended operation. Reuse that key
when retransmitting the same request. Approved schedules retain both decision
IDs and the original proposal digest. Directory names are scoped to the
workflow's own storage and grant checks. The directory confers no source or
execution permission on its own.
