# Acknowledge an installed release

An authenticated runtime principal that resolves a release while team objectives are enabled can receive a signed compact acknowledgement alongside the resolution. Install the verified resolution first. Then use the acknowledgement helper in optional monitoring code outside the inference path.

Python

```python
response = await fetch_fresh_resolution()
authority.install(response)
proof = response.get("acknowledgement")
if proof is not None:
    await authority.acknowledge(proof, send_acknowledgement)
```

TypeScript

```typescript
const response = await fetchFreshResolution();
authority.install(response);
if (response.acknowledgement !== undefined) {
  await authority.acknowledge(response.acknowledgement, sendAcknowledgement);
}
```

The application supplies the resolve and acknowledgement transports. The acknowledgement callback sends its single argument as JSON to `POST /v1/projects/{project}/runtime/{workflow}/acknowledgements`, using the same authenticated runtime identity and an idempotency key. Use a fresh resolve idempotency key for a new observation. Omitting the optional callback returns the verified JSON body for the application to send separately. Installation, cache reads, and rendering make no acknowledgement requests.

The helper requires a currently installed, usable pin and an exact match on its signed tenant, project, workflow, environment, generation, pin identifier, actor, issuance, expiry and signing key. It verifies the proof against the provisioned trust key. The callback receives only the compact proof. Request context, cohort details, the full lease and any unsigned response fields stay out of the acknowledgement. Invalid proofs and transport failures are visible to the caller and leave the serving pin unchanged. Applications can handle delivery errors independently of inference.

The [signing guide](signing.md) describes the proof domain and signer retirement.
