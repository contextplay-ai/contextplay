# Recoverable provider requests

The ordinary [framework observers](integrations.md) collect metadata. A separate Python SDK in `contextplay.replay_capture` captures recoverable inputs for explicitly approved synthetic calls. A bounded in-memory vault retains the exact OpenAI-shaped request at the application client boundary, plus an ordered normalized view, source provenance and outcome status. It makes no network calls by itself.

A wrapped client still executes the application's existing provider call. Recoverable capture requires a valid scoped grant and explicit capture intent for each logical invocation and attempt. The operator grants one subject permission for one provider, one run, and specific source identifiers. A request must contain validated JSON, with no known credentials or reasoning, to be recoverable. Duplicate invocation and attempt identities are rejected before another call can overwrite evidence.

## Exact and transformed replay

The example uses a synthetic provider. The application operator installs trusted replay ports independently of observation. Installing a callable pins its identity for this vault.

```python
from contextplay import digest
from contextplay.replay_capture import CaptureIntent, Provider, Substitute, Vault


class FixtureProvider:
    def generate(self, **request):
        return {"model": "synthetic-observed", "content": request["messages"][-1]["content"]}


vault = Vault()
client = FixtureProvider()
port = Provider(name="synthetic", invoke=client.generate)
vault.install(port)

author = vault.authorize("developer", "synthetic", "example-run", ["capture", "inspect", "replay"])
reviewer = vault.authorize("reviewer", "synthetic", "example-run", ["approve"])
wrapped = vault.wrap(client, author)

request = {
    "model": "synthetic-v1",
    "messages": [{"role": "user", "content": "Explain the example."}],
    "temperature": 0.2,
}
wrapped.generate(
    capture=CaptureIntent(invocation_id="example-call", editable=["/messages/0/content"]),
    **request,
)
capture_id = vault.capture_id(author, "example-call")

summary = vault.inspect(capture_id, author)
exact = vault.prepare(capture_id, author)
baseline = vault.execute(exact, author, port)

change = Substitute(
    pointer="/messages/0/content",
    expected_digest=digest("Explain the example."),
    value="Explain the example in one sentence.",
)
candidate = vault.prepare(capture_id, author, [change])
approval = vault.approve(candidate, reviewer)
edited = vault.execute(candidate, author, port, approval=approval)
```

Exact replay preserves the complete native body. The normalized view preserves message and content-part order, roles, tool IDs, recognized tool and output schema fields, and other native request fields. Requested and observed model IDs are distinct. The snapshot's physical boundary is the application's client request. Provider SDK middleware or transport can transform the request afterward.

A transformed plan carries an ordered list of substitutions and a digest of the capture identity, candidate body and substitutions. Only slots declared on the trusted original observation can be edited. A substitution requires a matching original field digest. The vault rejects overlapping changes, stale targets, modified plans, expired approvals and approvals from the executing subject. Replays resolve the same capture and recheck grants, source access, and provider identity immediately before the callable runs. The system does not rerender by substituting a hidden or missing source.

## Evidence, outcome and safety

| Record | Allowed behavior |
| --- | --- |
| Complete input at client boundary | Inspect metadata and replay with a matching grant and the installed provider port |
| Transformed plan from complete input | Preview the explicit edits and run only with a separately signed matching approval |
| Incomplete input or opaque values | Inspect metadata and blockers |
| Interrupted output after a native chunk | Inspect the interrupted outcome; exact input can still be replayed if available and authorized |
| Failed or interrupted call before confirmation | Inspect metadata; the client did not confirm input execution |
| Expired or revoked source | Inspect permitted metadata; preparation and execution reject the input |

A complete rendered request and complete source evidence are independent. The default source evidence flag is false. An integrated application can attach ordered `Source` records with source ID, version, value digest, occurrence, optional rank and expiration. An authorized source may be revoked per version or across all versions. `purge_expired()` removes local recoverable bodies when the capture or an input expires or is revoked. The vault has no server-side persistence or cross-process trust. Treat its grants, raw replay previews and source records as local operator data. The HMAC integrity check protects capture and permission records within that vault. Keep the authority that mints permissions and installs callables inside the trusted application. The SDK cannot attest a callable implementation or verify how a provider implements its native SDK.

The replay SDK rejects unobserved provider-managed context and external references. Hosted tool declarations are blocked. A trusted port may explicitly attest inert function proposals. Validated function proposals are returned as staged records and no tool function is executed. Structured outputs use self-contained JSON Schema and are validated on return. Text streaming replay uses an explicitly installed stream callable, retains the exact stream request flag, and returns original chunks. Tool or structured streaming requires another compatible boundary.

A generic capture artifact is never sent by the metadata collector. Applications may wrap an already instrumented client and select the same explicit invocation and attempt identity. Framework hooks and the metadata collector can then report the client observation separately; they cannot grant access to the local vault.

## Verification

Run `uv run pytest sdk/python/tests/test_replay_capture.py`. The test kit uses synthetic ports and covers ordered native request round trips, matching edits, separate approvals, scope expiry, source revocation, incomplete evidence, interrupted streaming, provider binding, hosted-tool denial, staged proposals and structured responses.


The TypeScript SDK exports `ProviderReplayVault` and `normalizeCapturedRequest` for explicitly captured native text calls. It shares the canonical request and substitution digest conventions, preserves ordered parts and native extensions, and checks provider identity, source revocation and distinct approval. Its execution port accepts text calls without tools, streaming or structured output. TypeScript vault records are independently sealed and do not import Python vault contents. Run `npm test` under `sdk/typescript` for its regression cases.
