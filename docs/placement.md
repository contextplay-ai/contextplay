# Move a workspace between service cells

This pilot gives one tenant and project a single active cell in an approved region. A signed directory entry tells the client which local endpoint to use. The receiving service verifies the actor, destination and current epoch against the same authoritative PostgreSQL primary used by the other cell. Both installations require the same encrypted project volume. The feature is off unless a team operator enrolls a scope.

```text
Independent signer ── signed epoch ──► operator install ──► PostgreSQL
                         │                                     ▲
                         ▼                                     │
                  client directory ──► local endpoint ──► scope check
                                                        │
                                                        ▼
                                               encrypted project volume

active A, epoch 1 ───► frozen A, epoch 2 ───► active B, epoch 3
```

Each admitted transaction runs behind a placement lock. A frozen scope refuses project work. An unavailable or expired route pauses that scope. A different tenant remains eligible. The service never selects an alternate geography. This workflow cannot coordinate independent database primaries or recover an unavailable authoritative database.

## Prepare a signed record

Use synthetic data and fresh keys in a disposable environment. Upgrade every binary before enrollment. Older binaries lack placement checks. Keep the placement signing seed off the service hosts and separate from release, backup and tenant keys. Provision `CONTEXTPLAY_PLACEMENT_SEED` as 32 random bytes in standard Base64 on the operator host. The following example generates a temporary seed for a local exercise.

```sh
export CONTEXTPLAY_PLACEMENT_SEED="$(openssl rand -base64 32)"
.venv/bin/python scripts/team_placement.py --public-key --output placement.pub
```

Create `request.yaml` for one project. Use a separate entry for every workspace enrolled together. The service validates the destination independently.

```yaml
- tenant: sandbox
  project: studio
  authority: lab
  region: us-east
  cell: cell-a
  legal_regions: [us-east]
  state: active
  lifetime_seconds: 3600  # One second to one day
  previous_sha256: null  # Only the first active record has no predecessor
```

```sh
.venv/bin/python scripts/team_placement.py --requests request.yaml --output active-1.json
```

The signer rejects duplicate fields and workspaces, invalid legal regions and conflicting predecessors. It creates the output exclusively. Save the signed record and the digest shown by the installer. Keep the public key and allowed endpoint list in independently trusted configuration. Send only the signed file and public key to the service host. Do not copy the private seed.

## Install and serve

Start with the [team setup](team.md). Configure the team file for the cell. All member scopes in this file must have matching active entries before a listener or worker can start. Use the same cell for service measurements if those are configured.

```yaml
region: us-east
placement:
  cell: cell-a
  authority: lab
  public_key: "<contents of placement.pub>"
  routes: active-1.json  # Relative to the team file, read only by the installer
```

```sh
target/debug/contextplay placement --team team.yaml
target/debug/contextplay serve --team team.yaml
```

The operator command requires direct access to the project database, current tenant keys and authorized object volume. It installs the entire requested set atomically and reports each epoch and payload digest. Reinstalling the identical current record is idempotent. Normal startup reads the stored history, checks the snapshot and pins the active epoch. Removing the configuration from an enrolled project cannot opt it out. A new epoch requires fresh processes for the affected tenant, including after same-cell renewal.

## Route a command

Create trusted `routing.yaml` on the client. The signed directory supplies a cell ID. Only the local file supplies destinations. Use separate API and collector origins with split intake. For an integrated service set both to the same origin. Use HTTPS outside loopback.

```yaml
tenant: sandbox
region: us-east
authority: lab
public_key: "<contents of placement.pub>"
routes: active-1.json
cells:
  cell-a:
    api: http://127.0.0.1:8417
    collector: http://127.0.0.1:8418
  cell-b:
    api: http://127.0.0.1:8517
    collector: http://127.0.0.1:8518
```

Set the usual scoped `CONTEXTPLAY_TOKEN` and unset `CONTEXTPLAY_URL`. The routed CLI verifies the signed record, checks its expiry and chooses the endpoint for this operation. It sends the epoch and payload hash, then checks both on successful responses. A different tenant's valid token cannot use the signed selection. No fallback or transparent mutation retry occurs.

```sh
target/debug/contextplay --routing routing.yaml workspace
target/debug/contextplay --routing routing.yaml --key capture-001 platform submit research observations event.json
```

## Transfer or renew

1. Stop new work for the moving scope and drain its admitted operations. For a renewal, keep the cell and state active. For a transfer, set the old cell's state to `frozen`. Set `previous_sha256` to the verified first payload digest.
2. Sign the updated request using `--previous active-1.json --output frozen-2.json`. On the source, change `placement.routes` to the new file and run the installer. An active connection or unexpired running job may prevent installation. Wait for the operation to finish and retry the identical signed record. Verify the frozen epoch.
3. Verify the destination's region, tenant keys, release controls and current object volume. Sign the next request with the target cell, active state, the frozen digest and `--previous frozen-2.json --output active-3.json`. Install under the destination configuration, start the new listeners and workers, and update the client's signed file and endpoint map.
4. Check generation, workflow identity and job status. Reconcile any unknown responses using the original request key and identical input. The old API, worker and collector remain fenced. To return to the former cell, repeat the sequence with higher epochs.

Keep an independent record of the last authorized transition. The signer can sign a proposed record offline. A signed file by itself cannot prove that the service has installed that epoch. An operator controlling the database and every independent copy can defeat continuity. See [recovery](governance-recovery.md#placement-continuity) before restoring.

## Verification

Run the [multi-process tests](placement-tests.md) and review the [storage contract](placement-storage.md). The separate [cell loss drill](placement-load.md) measures failure and recovery using local synthetic traffic. Qualification across zones and independent database failure domains remains open.
