# Private offline pilot deployment

ContextPlay's [private pilot](team.md) runs PostgreSQL, the API and the replay runner on one customer-controlled Linux host. It ships the built-in synthetic workflows and browser with remote inference disabled. Use this profile for disposable trials and controlled pilots on trusted hosts.

```mermaid
flowchart LR
    User -->|loopback or customer TLS ingress| Gateway
    Gateway -->|isolated bridge| API
    API -->|Unix socket| PG[(PostgreSQL)]
    Runner -->|Unix socket| PG
    API --> Objects[(Encrypted objects)]
    Runner --> Objects
```

Use Linux Docker Engine 28 or later with Compose v2 or later. The API bridge uses Docker's isolated gateway mode. PostgreSQL, replay runner and maintenance have no container network. The only port binding is the gateway on host loopback. Use a customer-managed TLS reverse proxy or an SSH tunnel for access from another machine. Keep the Docker socket outside the workload. [Docker network gateway modes](https://docs.docker.com/engine/network/port-publishing/#gateway-modes).

The containers run with read-only root filesystems, dropped capabilities, writable scratch limits and CPU, memory and process caps. PostgreSQL accepts only Unix-socket connections. The application database role owns its dedicated database and lacks cluster administration permissions. The API, runner and backup job access the same encrypted object volume. Keep both object and database volumes on an access-controlled, encrypted Docker data disk. The API and runner trust each other and receive the same tenant keys, member identities and release signing seed. Temporary execution state is plaintext on container tmpfs. Single-host containers do not meet the isolation requirements for untrusted application code or a remotely enrolled worker with short-lived grants.

## Build and sign

Run from the project root on a trusted build host. Base images are digest-pinned, Cargo builds with `--locked`, and uv installs locked Python dependencies. The image has no build credentials. The browser assets ship from `web/dist`. The first build fetches base images and locked dependencies. Use the same architecture for build and deployment.

```sh
export CONTEXTPLAY_STATE=/absolute/private/location/contextplay-pilot
python3 deploy/prepare.py "$CONTEXTPLAY_STATE"
docker compose -f deploy/compose.yaml --profile maintenance build

export CONTEXTPLAY_APP_IMAGE=contextplay-local:app
umask 077
# Set these on the signing host. Keep the private seed outside application state.
export WORKER_BUILD_KEY=/absolute/signing/location/worker-seed
export WORKER_BUILD_EXPIRY=1798761600  # Example Unix timestamp. Set an approved future expiry.
(set -C; openssl rand -base64 32 > "$WORKER_BUILD_KEY") # Only at initial enrollment.
docker run --rm -i --network none --read-only \
  --entrypoint /opt/contextplay/.venv/bin/python "$CONTEXTPLAY_APP_IMAGE" \
  /opt/contextplay/attest-worker.py --expires-at "$WORKER_BUILD_EXPIRY" \
  < "$WORKER_BUILD_KEY" > "$CONTEXTPLAY_STATE/seals/worker.json"
docker run --rm -i --network none --read-only \
  --entrypoint /opt/contextplay/.venv/bin/python "$CONTEXTPLAY_APP_IMAGE" \
  /opt/contextplay/build-key.py \
  < "$WORKER_BUILD_KEY" > "$CONTEXTPLAY_STATE/seals/worker-public-key"
chmod 0444 "$CONTEXTPLAY_STATE"/seals/worker*
```

Distribute the public key through a trusted operator channel. The startup verifier checks the Ed25519 signature, expiration, interpreter and worker package. Rust also verifies the signed Python worker at each launch. The attestation covers the worker files and the interpreter bytes. The surrounding image, other dependencies and Compose recipe are covered by signing the transfer bundle.

For a disconnected site, export the four images with `docker save -o images.tar contextplay-local:app contextplay-local:db contextplay-local:gateway contextplay-local:backup`. Package the archive with `deploy/compose.yaml`, `deploy/team.yaml`, `deploy/prepare.py`, the worker seal and its public key. Publish a SHA-256 manifest for those files and sign the manifest with your independently-distributed release key. For example, `openssl dgst -sha256 -sign "$RELEASE_PRIVATE_KEY" -out SHA256SUMS.sig SHA256SUMS` with an RSA release key. On the destination verify with `openssl dgst -sha256 -verify "$RELEASE_PUBLIC_KEY" -signature SHA256SUMS.sig SHA256SUMS`, then `sha256sum -c SHA256SUMS` before `docker load -i images.tar`. The deployment uses `--no-build --pull never` and requires no network download after import. Keep the build keys on the signing host.

## Start and operate

Initialize the site state once with `python3 deploy/prepare.py "$CONTEXTPLAY_STATE"` and copy the verified seal and worker public key into its `seals` directory. Keep this owner-private directory outside the source checkout. The parent directories protect the named secret files from other host users. File-backed Compose secrets are mounted individually so recipients can read only the assigned files. The startup wrappers resolve them to environment variables inside the container. Anyone with privileged access to the host or container can inspect those processes. Store the tenant and release keys in a separate secure backup. Recreating the directory generates different keys and makes existing objects unreadable.

```sh
docker compose -f deploy/compose.yaml up --detach --wait --no-build --pull never
docker compose -f deploy/compose.yaml ps
curl --fail http://127.0.0.1:8417/ >/dev/null
```

The API health check calls the operations route with its operator credential, exercising both authorization and the database without exposing that credential in the command. The runner exits and retries on startup failures. Check job state and queue age through the authorized operations API. Docker's restart policy handles process exits. An unhealthy container requires operator investigation. Browser authors, reviewers and publishers sign in with the corresponding synthetic token from the state directory. Use separate actors and keep the operator and runtime tokens separate from end-user credentials.

The PostgreSQL image uses a private socket at `/var/run/postgresql` during initialization. Compose provides a writable tmpfs at its canonical path, `/run/postgresql`. Application services and the database health check use the shared socket at `/run/cp-pg`. PostgreSQL listens on both Unix sockets, with TCP disabled.

If a previous first boot failed before creating the `contextplay` role and database, the data volume may already contain `PG_VERSION`. PostgreSQL skips its initialization scripts on subsequent starts with that volume. Check the database logs and verify the role and database as an administrator before resuming service. Preserve the original volumes and state while investigating. For a confirmed disposable first boot, start with a new Compose project and separate state directory. For installations with existing data, use a verified backup and the recovery procedure below or repair the original cluster under operator control.

## Optional split collector

The default stack serves captures through the existing API. To give capture intake its own bounded process, prepare the split policy from the same pilot team settings and apply the collector overlay. On an existing pilot, stop the default writers before activating the policy.

```sh
python3 deploy/prepare-collector.py "$CONTEXTPLAY_STATE"
docker compose -f deploy/compose.yaml stop gateway api runner
docker compose -f deploy/compose.yaml -f deploy/compose.collector.yaml \
  up --detach --wait --no-build --pull never
```

The generated policy adds the collector permission to the existing synthetic author. API, runner, collector and maintenance mount the same policy read-only and reuse the existing credentials and signing and tenant keys. The collector has a separate CPU, memory and process limit, shares only the private API network with the gateway, and uses the PostgreSQL Unix socket. It exposes no host port.

The gateway forwards only POST requests for project `events:batch`, registered workflow `events:batch`, and registered workflow `observations` to the collector. GET observations and all other control traffic still go to the API. The gateway resolves its upstreams at request time and starts once the API is healthy. A collector startup failure or outage affects capture routes while control traffic remains available. The gateway streams request bodies to preserve the collector's upload deadline. The persisted collector policy pin fences writers that start with disabled or stale admission settings. Use the same current team policy whenever restarting or recovering an opted-in installation.

Include `deploy/compose.collector.yaml`, `deploy/nginx.collector.conf` and `deploy/prepare-collector.py` in the verified deployment bundle when using the overlay. It reuses the same four images.

## Automated local drill

Run this from the project root with the locked Python environment, a local Docker Unix socket, Linux Engine 28 or newer and Docker Compose. The first build needs access to the pinned base images and package registries. The actual experiments use synthetic inputs with remote inference disabled.

```sh
uv sync --locked
.venv/bin/python deploy/drill.py > /tmp/contextplay-drill.json
```

The [drill](../deploy/drill.py) builds four images with disposable tags and generates fresh state, signing keys and credentials. By default it runs both the standard and split collector profiles. Select one with `--profile default` or `--profile split`. It disables automatic restarts so a boot failure is visible. Every gateway gets a random port on IPv4 loopback. Only the generated Compose projects, scratch volumes and image tags are removed on exit. Docker can retain build cache. An abrupt process or machine shutdown may require manual cleanup of the affected test project.

1. Check that the application image verifier refuses both a missing seal and a modified one. Boot from a blank database volume, serve Slides Studio, and check the [signed channel, two replay scopes and registered workflow](drill-api.md).
2. Send a synthetic capture through the gateway. In split mode, stop the collector and verify the gateway rejects a new write with 502 or 504 while the API still serves the exact call. The split gateway allows three seconds for DNS resolution and three seconds for connection establishment. These limits are independent of its response read timeout.
3. Stop all writers, create a registry snapshot and separately authenticated deletion checkpoint on distinct temporary volumes, then stop the source database. Use a fresh project with new passwords and member tokens. Retain the tenant and release keys, worker seal and backup key. Restore with both artifacts mounted read-only. Reject an altered checkpoint digest before accepting the correct one.
4. Compare the signed release, original job and report identities, complete report hashes, and the full capture digest. Repeat all three jobs with fresh IDs, the same worker and unchanged release. The JSON report includes the runtime versions, image IDs, counts and digests. It excludes secrets, prompts and model responses.

The drill inspects the running containers' read-only roots, dropped capabilities and network modes. It checks for the absence of an IPv4 default route in the API, worker, database and optional collector. The gateway also joins the edge network and can have outbound connectivity. The tests use one host and colocated storage. Separate trust custody, externally managed keys, network policy validation, independent vulnerability scans, production recovery objectives and regional failover require further qualification.

## Recovery drill

The maintenance image includes the [governed and collector restore checks](governance-recovery.md). Use the current database schema and keep the API, workers and any collector stopped. For governed scopes and scopes with collector admission enabled, capture a fresh backup and independently retained checkpoint together whenever covered state changes. Protect the latest digest separately. Refuse service if the current state cannot be verified. Provide enough memory for affected SQLite snapshots and verify that the maintenance interpreter supports SQLite serialization before a recovery drill.

Assign the installation a stable UUID in `RECOVERY_AUTHORITY`. Use an encrypted backup destination and an independent, encrypted deletion checkpoint directory in `DELETION_DIR`. For standard rootful Docker on Linux, give writable directories to UID/GID 10001 with mode 0700. For rootless or remapped Docker, apply ownership for the corresponding mapped ID. Store the backup authentication key separately from the backups. Set `DELETION_KEY_FILE` to an absolute path to an independently stored random 32-byte Base64 key distinct from the backup key. Make that file readable by the maintenance UID and keep its host parent directory owner-private.

Choose the commands for the installed stack before creating either recovery artifact.

Default stack

```sh
pilot_compose() { docker compose -f deploy/compose.yaml "$@"; }
pilot_compose stop gateway api runner
```

Split collector stack

```sh
pilot_compose() { docker compose -f deploy/compose.yaml -f deploy/compose.collector.yaml "$@"; }
pilot_compose stop gateway api runner collector
```

Keep PostgreSQL available and use the selected Compose configuration throughout maintenance.

```sh
sudo chown 10001:10001 "$CONTEXTPLAY_STATE/backups" "$DELETION_DIR"
pilot_compose run --rm --no-deps --pull never backup \
  snapshot --authority "$RECOVERY_AUTHORITY" --backup /backups/run-01
# Export from the current trusted registry while writers are stopped.
pilot_compose run --rm --no-deps --pull never \
  -v "$DELETION_KEY_FILE:/run/secrets/deletion_key:ro" \
  -v "$DELETION_DIR:/deletion" backup \
  checkpoint --authority "$RECOVERY_AUTHORITY" --checkpoint /deletion/current.json
pilot_compose up --detach --wait --no-build --pull never
```

Retain the printed checkpoint digest through a separate trusted channel. Export a new checkpoint at a new path whenever covered state changes or the previous checkpoint expires. Restore with the latest trusted digest and its checkpoint file. Leave the affected installation offline if current deletion state cannot be established.

For a restore, use a fresh Compose project and a separate state directory. Initialize it and copy the original tenant key, release signing seed, worker seal and its public key, and backup authentication key from trusted storage. Copy the verified backup directory and retain read access for the maintenance UID. Set `CONTEXTPLAY_STATE` to the new state directory and `CURRENT_DELETION_DIGEST` to the latest independently verified digest. Keep the API, runner and collector stopped throughout the restore because their initial setup creates the schema. For an opted-in deployment, provision the current `collector-team.yaml` in the recovery state directory and use the collector overlay for restore and subsequent startup.

```sh
pilot_compose -p contextplay-recovery \
  up --detach --wait --no-build --pull never db
pilot_compose -p contextplay-recovery \
  run --rm --no-deps --pull never \
  -v "$DELETION_KEY_FILE:/run/secrets/deletion_key:ro" \
  -v "$DELETION_DIR:/deletion:ro" \
  -v "$CONTEXTPLAY_STATE/secrets/CONTEXTPLAY_SANDBOX_KEY:/run/secrets/CONTEXTPLAY_SANDBOX_KEY:ro" \
  backup restore --authority "$RECOVERY_AUTHORITY" --backup /backups/run-01 \
  --checkpoint /deletion/current.json --expected-checkpoint-digest "$CURRENT_DELETION_DIGEST" \
  --team /run/contextplay/team.yaml
```

The maintenance utility authenticates the deletion checkpoint and archive, requires an empty database and a new objects directory, and checks restored pointers after applying current tombstones. Follow the [recovery drill](operations.md#backup-and-recovery-drill) before making the restored instance reachable. Keep the old writers fenced.

## Deployment evidence

`uv run --locked python deploy/test_deployment.py` checks generated configuration, secret permissions, the default and split Compose plans, and method-specific gateway routing without starting containers. It also runs the packaged recovery scripts from a temporary directory, using the locked host environment for the CLI import, help and restore argument checks. The image builds check the compiled application, installed worker fingerprint inputs, both browser entry pages, the maintenance CLI and the PostgreSQL client binaries as the runtime UID. On a clean Linux Engine host, build the images, verify that initial startup rejects missing and tampered seals, exercise a signed queued replay, check DNS and outbound reachability from each service and recover a snapshot in a fresh Compose project. Record the image identifiers, engine version and drill results before treating the recipe as qualified.

This profile leaves the proposed regional service, customer-runner enrollment protocol, provider broker, per-attempt VM isolation, key rotation and signed provenance policy as separate delivery work.
