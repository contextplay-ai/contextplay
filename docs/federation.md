# Team identity federation

Federation is an optional team configuration for synthetic projects. ContextPlay acts as an OAuth resource server. An operator pins a single issuer and its public verification keys, and provisions each member's organization, subject, client ID, and local roles. The default team configuration uses [static tokens](team.md#identity-and-permissions).

## Configure the pilot

Add the following block to a copy of [the team configuration](../team.example.yaml). Replace all tenant member lists with federated members. The example keeps the rest of the team settings, including the PostgreSQL connection, separate release signing key, and separate tenant keys. Use the same files for the API and worker.

```yaml
federation:
  issuer: https://issuer.example
  audience: contextplay
  trust: identity.yaml   # Relative to the team YAML or an absolute operator path.
  max_token_seconds: 300 # 1–900 seconds, measured from issue time to expiry.
  step_up_acr: "urn:example:mfa"
  step_up_seconds: 120   # 1–900 seconds since active user authentication.
  browser:               # Omit for API clients and workloads only.
    client_id: studio-browser
    authorization_endpoint: https://issuer.example/authorize
    token_endpoint: https://issuer.example/token
    redirect_uri: http://127.0.0.1:8417/auth/callback
tenants:
  - name: sandbox
    key_env: CONTEXTPLAY_SANDBOX_KEY
    members:
      - actor: author
        identity:
          organization: sandbox-org
          subject: author-subject
          client_id: studio-browser
          kind: human
        roles: [viewer, editor, payload, replay]
      - actor: collector
        identity:
          organization: sandbox-org
          subject: collector-workload
          client_id: collector-client
          kind: workload
        roles: [collector]
```

Each populated tenant uses one distinct organization. Subjects and client IDs are compared exactly with no normalization. Configure immutable provider subject identifiers and unique local actors. A federated actor stays bound to its identity across restarts so old receipts, jobs and approvals cannot transfer to a different principal. Omit `token_env` from all members when federation is enabled. Removing the federation configuration cannot reopen an existing federated scope with static tokens.

Configure the authorization server to use the audience above as the resource identifier and issue the project's exact name from `config.yaml`. Issuer and browser URLs require HTTPS, with literal `http://127.0.0.1:<port>` allowed for disposable loopback tests. They carry no query, fragment, or embedded credentials. The browser redirect must use the workbench origin and the exact `/auth/callback` path. Register that redirect with the provider and enable cross-origin access to its token endpoint for this workbench origin.

Put `identity.yaml` in the operator directory. Replace the sample value with the provider's standard padded Base64 encoding of its raw 32-byte Ed25519 public key. The JWT `kid` has to match the corresponding pinned entry.

```yaml
keys:
  - kid: issuer-2026-12
    public_key: "<standard Base64 Ed25519 public key>"
disabled: []    # Each entry has organization and subject.
revoked_jti: [] # List of token identifiers.
not_before: 0   # Reject every token issued before this Unix second.
```

The API and worker reread this file as needed. A missing, unreadable, invalid or oversized file denies access. The limit is 1 MiB. Use a regular file and atomically rename updates into place. Keep only public keys here and keep issuer signing separate from the ContextPlay release key. For rollover add the new key, switch the issuer, then remove the retired key. Remove an entry to invalidate sessions signed by that key. Replacing the bytes under the same key ID also invalidates already admitted sessions. Add a token ID to `revoked_jti` for one-token revocation. Add an `{organization, subject}` pair to `disabled` to revoke that person's or workload's access and make the person's existing reviews ineligible. A cutoff applies across all keys and subjects. Restart the API and worker to change member mappings or local roles. Keep offboarding and revocation changes in the live operator directory when restoring a database backup.

## Browser, workload and API access

The team router exposes public browser settings under `GET /v1/auth/config`. It excludes key material, trust file details and member mappings. Interactive clients use the authorization code grant with S256 PKCE, a one-time state value, and an exact issuer check on the authorization response before exchanging a code. The issuer must return the `iss` parameter. The browser registration is a public client and uses no client secret. After exchange, the browser presents the access token to `GET /v1/auth/session`. This route checks for an enabled human member mapped to the configured browser client ID. The active browser tab holds the bearer in memory until sign-out, reload or expiry. For workloads, acquire an access token using the issuer's managed workload identity flow and the preconfigured client ID. Use that token via the existing SDK, CLI or HTTP bearer header. [OAuth security practice](https://www.rfc-editor.org/rfc/rfc9700.html#section-2.1.1), [authorization response issuer](https://www.rfc-editor.org/rfc/rfc9207.html#section-2).

The pilot accepts a compact signed access JWT up to 8 KiB. Its protected header has `typ` equal to `at+jwt` or `application/at+jwt`, `alg` equal to `Ed25519` or legacy `EdDSA` pinned to Ed25519, and the pinned `kid`. Include `iss`, `aud`, `sub`, `org_id`, `client_id`, `jti`, `iat`, `exp`, `project`, and `scope`. The audience must name exactly one resource. The scope must be exactly `contextplay`. Numeric dates are integer Unix seconds and the validity window is enforced without clock skew. Optional `nbf` sets the earliest acceptance time. Signed claims cannot grant a local role. The pilot profile accepts bearer tokens, denies tokens with a confirmation claim, and has no remote key discovery or token introspection. [JWT access-token validation](https://www.rfc-editor.org/rfc/rfc9068.html#section-4), [JWT security practice](https://www.rfc-editor.org/rfc/rfc8725.html#section-3), [Ed25519 JOSE identifier](https://www.rfc-editor.org/rfc/rfc9864.html#section-2.2).

A protected approval or release change needs an authorized human member, a signed `acr` that equals `step_up_acr`, and a signed `auth_time` inside the configured age. The API returns HTTP 401 with `STEP_UP_REQUIRED` and a `WWW-Authenticate` challenge carrying `insufficient_user_authentication`, `acr_values` and `max_age` when valid membership and route permissions need stronger authentication. Obtain a fresh access token with that assurance and retry the explicit operation. The local role, independent reviewer, generation, evidence and source-grant checks still apply. [OAuth step-up challenge](https://www.rfc-editor.org/rfc/rfc9470.html#section-3).

Queue admission seals only the verified identity metadata needed to recheck the submitting member, key and token lifetime. Expiry, key withdrawal, or offboarding can prevent a queued job from starting or publishing its result. Submit new authorized work with a fresh credential and idempotency key after a terminal access failure. Denial audits for known members use local actor IDs and bounded action and decision codes. Keep workflow grants separate from identity and deploy this pilot with synthetic data.

## Verify locally

```sh
cargo test --locked --bin contextplay team::identity
cargo build --locked
node tests/identity.mjs
```

The tests use generated keys and disposable PostgreSQL. They exercise claim and signature validation, key rotation, live offboarding, staged approval, tenant isolation and queue and publication fences. Run the [browser suite](identity-browser-tests.md) to verify the authorization code flow. The evidence is for the synthetic pilot. An external issuer and managed workload integration require verification with that provider.
