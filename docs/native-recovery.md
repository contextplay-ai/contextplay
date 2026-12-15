# Recover a paused native graph on one host

A reviewer can close a process at a human interrupt and continue in another process. The worker saves encrypted state only when explicitly asked to suspend. The default [native registration](native-forks.md) stays in memory. Use synthetic data unless the data owner has authorized storage of the entire selected state, including earlier answers, prompts, fixtures and tool arguments.

```mermaid
flowchart LR
    A[Paused native thread] --> B[Detach and encrypt]
    B --> C[Store ticket in trusted host records]
    C --> D[Verify build, pin, sources and permissions]
    D --> E[Check native round trip]
    E --> F[Consume SQLite row]
    F --> G[Claim ticket on independent volume]
    G --> H[Reauthorize and issue fresh challenge]
    H --> I[Approve exact responses and resume]
```

## Verify the build before loading the graph

Package the graph sources and all factory inputs in one immutable directory. Include the deployed `uv.lock` and a `settings.json` object with non-secret closure settings. Keep credentials outside the directory. Copy the [example YAML](../sdk/native-build.example.yaml) to an operator-controlled location. Select the directory, receipt path outside it, public key environment variable, tenant, project and workflow. The signed profile uses the same scope as the release authority.

On the build host, use the intended interpreter, locked environment and installed ContextPlay package. Send the dedicated Base64 Ed25519 private seed to standard input through the signing system. The public key in the worker's configured environment variable is the Base64 encoding of the 32 raw public bytes. Use separate keys for build signing, release signing and vault encryption.

```sh
.venv/bin/python scripts/attest-native.py --config native-build.yaml \
  --expires-at "$BUILD_EXPIRY_UNIX_SECONDS" < "$PRIVATE_SEED_FILE" > native-build.json
```

An expiring [Ed25519 signature](https://cryptography.io/en/latest/hazmat/primitives/asymmetric/ed25519/) covers the revision and deadline. The revision binds the scoped signer, file names and bytes in the application and SDK, interpreter digest and three LangGraph and LangChain package versions. Renewing the deadline on the same build with the same signer preserves the revision. A newly signed change to settings still changes the revision. A pending run cannot follow that change.

Verify the package **before importing the graph** and start each registration from a freshly verified build. The host must load that exact package in a clean process, make code and settings read-only, isolate import paths and use an empty trusted bytecode cache. The inventory excludes `__pycache__` and rejects symlinks in the scanned tree. The lockfile records the dependencies intended for installation. File checks cannot prove the contents of imported dependencies, runtime globals, monkey patches or which factory the host executes. Keep all replay-specific factory values in the signed settings. Use a separate sandbox for untrusted code.

## Configure independent claims

Enable [the encrypted SQLite vault](fork-store.md) in the operator YAML. For restores that might use a backup, provision an independent owner-only directory **once** on a separately protected POSIX volume. Keep its identity, latest tickets and grant state outside SQLite backups.

```python
from contextplay.integrations.fork_claims import ForkClaims

provisioned = await ForkClaims.provision(absolute_claim_directory)
await host.save_authority_id(provisioned.authority_id)
```

For each worker use the configured path, current identity and authenticated scope. Use `pathlib.Path` for `absolute_claim_directory` and `host.build_yaml`. In this example `host` supplies the application's own identity, authorization and deployment services. Load the current trust set, revocations and erasure records before allowing a restore.

```python
from contextplay.integrations.fork_build import NativeBuild
from contextplay.integrations.fork_claims import ForkClaims
from contextplay.integrations.fork_store import ForkStore, ForkStoreConfig
from contextplay.integrations.langgraph_fork import (
    ForkApprovalPolicy, ForkAuthorization, ForkDurability, RegisteredFork,
)

scope = dict(tenant=host.tenant, project=host.project, workflow=host.workflow)
build = await NativeBuild.verify(host.build_yaml, **scope)
factory = host.load_verified_factory(build.revision)
claims = ForkClaims(absolute_claim_directory, await host.current_authority_id())
store = await ForkStore.open(ForkStoreConfig.load(host.vault_yaml))
policy = ForkDurability(store=store, claims=claims, policy_revision=host.policy_revision, **scope)

async def authorize(request: ForkAuthorization) -> bool:
    await build.check(request)
    return await host.authorize_actor_and_sources(request)

registration = RegisteredFork(
    lambda: factory(build.settings),
    revision=build.revision,
    authority=host.release_authority,
    entries=host.approved_entries,
    outputs=host.approved_outputs,
    child_permissions=host.child_permissions,
    approval=ForkApprovalPolicy(authorize, ttl_seconds=host.approval_ttl),
    durability=policy,
)
```

The build check requires a scoped release authority. Permission checks still belong to the host. Check principal, action, arm, source checkpoint and read grants on every callback. Supply the original approved fixture versions, arguments and results and the authoritative current read versions for a suffix. Follow the [suspend and restore example](native-forks.md). Let the user review the new challenge. Old approvals never transfer. A newer release may be active for new runs, while the restored graph continues under an unexpired, unrevoked original pin.

## Cancel, restore and clean up

After checking the actor's cancellation permission, call `await claims.cancel(store, policy.scope(arm), ticket)` and retire the authenticated ticket in the host's records. Calling `store.cancel` alone affects one database. Use it only for registrations without independent claims.

A successful claim creates an empty digest-named marker through [exclusive creation](https://pubs.opengroup.org/onlinepubs/9799919799/functions/open.html) and [syncs](https://docs.python.org/3/library/os.html#os.fsync) the marker and directory. All workers must use the same current directory. Preserve it when restoring a database. The directory identity check detects replacement with a freshly provisioned directory. Rolling back the directory or cloning it with the same identity defeats the fence. If freshness is uncertain, disable recovery, invalidate outstanding records and provision new storage and trust. Never silently replace a missing directory. Retire an old directory only after all workers using it have stopped and all its tickets have expired or been invalidated.

Transfer is **at most once**. A worker can lose progress after consuming a ticket or before returning it. Treat timeouts and interrupted commits as uncertain. Reconcile with the host before starting a separate experiment. A cancelled background write can leave unreachable ciphertext. Run `await store.purge_expired()` in batches until it returns zero. This local protocol does not cover distributed consensus, power-loss qualification or live effect delivery.

## State and regression checks

For application input schemas that support Python 3.11, import `TypedDict` from `typing_extensions` so [Pydantic can validate the root input](https://pydantic.dev/docs/validation/latest/errors/usage_errors/#typed-dict-version).

The data-only codec records each [native checkpoint](https://docs.langchain.com/oss/python/langgraph/persistence), parent link and pending task write, including child namespaces. It checks the rebuilt saver against the original record before resumption. The codec accepts bounded scalar and container values, six explicit [message types](https://docs.langchain.com/oss/python/langchain/messages), dynamic interrupts with plain data, ordinary Send values and Overwrite. Unsupported objects, malformed tags, changed native versions, missing parents and failed round trips are refused. At most 4,096 checkpoints and 16 MiB of encoded checkpoint data are accepted. The vault limit also applies to the complete handoff and defaults to 4 MiB. Follow the [interrupt rules](https://docs.langchain.com/oss/python/langgraph/interrupts) because a node can restart. Stage effects through the registered ports.

```sh
uv run --locked pytest -q sdk/python/tests/test_fork*.py
```

The [process test](../sdk/python/tests/test_fork_process.py) signs a temporary application, starts a nested graph and restores two successive human pauses in fresh interpreters. It checks a release change, revoked pin, newly signed settings, staged proposals, five processes using separate database copies and an actual rollback of the vault after a worker exits without acknowledging the caller. The [claims tests](../sdk/python/tests/test_fork_claims.py) exercise cancellation and concurrent transfer. These tests use synthetic inputs and ephemeral keys.
