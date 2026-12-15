# Signed team placement

Team placement optionally assigns a tenant-project scope to a named cell in
one operator-approved region. Participating cells share one authoritative
PostgreSQL primary and must have the authorized object volume and tenant
key. The first enrollment can precede creation of the project's snapshot.

Configure the trusted destination and verifier in the team YAML.

```yaml
region: example-east
placement:
  cell: cell-a
  authority: example-placement
  public_key: "<standard Base64 Ed25519 public key>"
  routes: signed-routes.json
```

Use a placement signing key separate from the application's release-signing
key. The routes file is read by `contextplay placement --team team.yaml`
and must be relative to the team file. Ordinary servers and workers read
placement from PostgreSQL. Each configured scope must have a current active
record for the same cell and region. Enrolled scopes require placement
configuration.

## Signed records

The operator file is a JSON array with one envelope per installed scope.
Each envelope contains `payload` and `signature` as standard Base64.
The payload is the exact UTF-8 JSON bytes. Sign those bytes with Ed25519
after prefixing the ASCII string `contextplay.placement.v1` and one NUL byte.
The payload fields are:

| Field | Contract |
|---|---|
| `format` | Integer `1`. |
| `authority`, `tenant`, `project` | Trusted authority and configured scope. |
| `region`, `cell`, `legal_regions` | Target region and cell, with the region present in the unique list of allowed regions. |
| `epoch`, `state` | Positive consecutive epoch and `active` or `frozen`. |
| `previous_sha256` | JSON null on first enrollment. Later epochs link to the lowercase SHA-256 of the predecessor's exact raw JSON bytes. |
| `issued_at`, `expires_at` | Unix seconds with a positive lifetime of at most 86400 seconds. |

The first record must be active at epoch 1. Every change must advance by one
epoch and link to the current signed record. Renew an active route in its
current cell. For a transfer, stop admissions at the source, let active
connections and job leases drain, and install a frozen record in that
source cell. Then install the next active record using the destination
cell's settings. Both steps stay within the enrolled region. The installer
authenticates the current stored snapshot with the destination volume and
tenant key before accepting an active epoch. Start the destination service
after the change so it pins the new epoch.

## Storage and fences

The authoritative tables retain the current anchor and every signed history
record. The anchor binds the tenant, project, region, authority and public
key. Startup and installation verify the complete chain in bounded pages.
A rolled-back or missing anchor blocks access when signed history remains.
Startup also verifies the current object on the configured volume after
enrolling its team key.

Scoped connections hold a shared PostgreSQL placement lock until they close,
including on unenrolled scopes. A route installation needs the exclusive
transaction lock. It cannot overlap an admitted connection. The process
pins its exact startup epoch, so an older process remains fenced even if a
later epoch returns to its original cell. Ordinary admission and commit
checks verify the applicable epoch and signed deadline against the database
clock.

Preserve the independently trusted latest placement anchor and history
during recovery. A backup that predates an acknowledged change needs that
continuity evidence before serving. This design assumes one authoritative
primary. It does not provide cross-region ownership transfer or active-active
coordination. Stop binaries built before placement support before enrolling a
scope.

Run the signature and transition tests with
`cargo test --locked --bin contextplay team::placement`.
