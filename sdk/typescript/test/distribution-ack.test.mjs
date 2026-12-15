import assert from "node:assert/strict";
import {generateKeyPairSync, sign} from "node:crypto";
import {test} from "node:test";
import {canonical, PlatformAuthority, SigningTrust} from "../dist/index.js";

const digest = "a".repeat(64);
const ackDomain = "ContextPlay\0distribution-ack\0v1\0";
const platformDomain = "ContextPlay\0platform\0v2\0";
const signed = (privateKey, payload, domain) => ({
  payload, signature: sign(null, Buffer.from(domain + canonical(payload)), privateKey).toString("base64"),
});
function response(key, named, generation = 1) {
  const scope = {tenant: "sandbox", project: "studio", workflow: "research", actor: "runtime"};
  const time = {issued_at: 100, expires_at: 130};
  const pin = {environment: "production", pin_id: "pin-" + generation, generation};
  const signer = named ? {key_id: "pilot", epoch: 1} : {};
  const record = {...pin, ...time, workflow_digest: digest, version: digest,
    context: {private: "synthetic context"}, canary: false, evidence: null, policy_digest: digest, worker_digest: digest};
  const lease = {...scope, ...time, ...signer, format: named ? 2 : 1, kind: "resolve", record, cohort_key: null};
  const compact = {...scope, ...time, ...pin, key_id: null, epoch: null, ...signer,
    format: "contextplay-distribution-ack-v1"};
  return {attestation: signed(key, lease, named ? platformDomain : ""),
    acknowledgement: signed(key, compact, ackDomain), other_unsigned_body: "must never be sent"};
}

for (const named of [false, true]) {
  test(`opt-in acknowledgement for installed ${named ? "named" : "single-key"} leases`, async () => {
    const {privateKey, publicKey} = generateKeyPairSync("ed25519");
    const raw = publicKey.export({type: "spki", format: "der"}).subarray(-32).toString("base64");
    const trust = named ? new SigningTrust(1, {pilot: raw}) : raw;
    const authority = new PlatformAuthority({tenant: "sandbox", project: "studio", workflow: "research",
      environment: "production", workflowDigest: digest}, trust);
    const fresh = response(privateKey, named);
    const proof = fresh.acknowledgement, sent = [];
    const send = async body => {
      sent.push(structuredClone(body));
      body.acknowledgement = null;
    };

    authority.accept(fresh, 101);
    await assert.rejects(authority.acknowledge(proof, send, 101), /no verified/);
    const installed = authority.install(fresh, 101);
    for (const bad of [
      fresh,
      fresh.attestation,
      signed(privateKey, {...proof.payload, actor: "peer"}, ackDomain),
      signed(privateKey, {...proof.payload, generation: true}, ackDomain),
      signed(privateKey, {...proof.payload, expires_at: 129}, ackDomain),
      signed(privateKey, {...proof.payload, pin_id: "other"}, ackDomain),
      signed(generateKeyPairSync("ed25519").privateKey, proof.payload, ackDomain),
      signed(privateKey, proof.payload, platformDomain),
    ]) {
      await assert.rejects(authority.acknowledge(bad, send, 101), /acknowledgement|invalid signature/);
    }
    await assert.rejects(authority.acknowledge(proof, send, 130), /expired/);
    const expected = {acknowledgement: proof};
    assert.deepEqual(await authority.acknowledge(proof, undefined, 101), expected);
    assert.deepEqual(sent, []);
    assert.deepEqual(await authority.acknowledge(proof, send, 101), expected);
    assert.deepEqual(sent, [expected]);
    await assert.rejects(authority.acknowledge(proof, async body => {
      assert.deepEqual(body, expected);
      throw new Error("collector offline");
    }, 101), /collector offline/);
    assert.equal(authority.resolve(101), installed);

    const next = response(privateKey, named, 2);
    authority.install(next, 101);
    await assert.rejects(authority.acknowledge(proof, send, 101), /does not match current pin/);
    if (named) {
      trust.rotate(2, {});
      await assert.rejects(authority.acknowledge(next.acknowledgement, send, 101), /retired signing key/);
    }
    assert.deepEqual(sent, [expected]);
  });
}
