import assert from "node:assert/strict";
import test from "node:test";

import { digest, ProviderReplayVault } from "../dist/index.js";

const request = {
  model: "offline-model",
  messages: [
    { role: "system", content: "Answer clearly." },
    { role: "user", content: [{ type: "text", text: "Use synthetic input." }] },
  ],
  extensions: { ordered: [1, 2], absentDistinction: null },
  temperature: 0.4,
};

test("observed native request, ordered text, exact replay and separate approval", async () => {
  const vault = new ProviderReplayVault();
  const grant = vault.authorize("author", "local", "run", ["capture", "inspect", "replay"]);
  const reader = vault.authorize("reviewer", "local", "run", ["approve"]);
  const calls = [];
  const native = async (body) => {
    calls.push(body);
    return { model: "observed", content: body.messages[0].content };
  };
  vault.install("local", native);
  await vault.capture(grant, { invocationId: "initial", editable: ["/messages/0/content"] }, request, native);
  const captureId = vault.captureId(grant, "initial");
  assert.equal(vault.inspect(captureId, grant).observedModel, "observed");
  const baseline = vault.prepare(captureId, grant);
  assert.deepEqual(baseline.native, request);
  assert.deepEqual(baseline.normalized.messages[1].parts, request.messages[1].content);
  await vault.execute(baseline, grant);
  assert.deepEqual(calls[1], request);
  const edit = { pointer: "/messages/0/content", expected_digest: digest("Answer clearly."),
    value: "Use one phrase." };
  const candidate = vault.prepare(captureId, grant, [edit]);
  await assert.rejects(vault.execute(candidate, grant), /separate approval/);
  const approval = vault.approve(candidate, reader);
  assert.equal((await vault.execute(candidate, grant, approval)).response.content, edit.value);
  const newer = vault.prepare(captureId, grant, [{ ...edit, value: "A new candidate." }]);
  await assert.rejects(vault.execute(newer, grant, approval), /matching approval/);
  assert.equal(calls.length, 3);
});

test("opaque data, revoked sources, and hosted tools cannot be replayed", async () => {
  const vault = new ProviderReplayVault(() => 100);
  const grant = vault.authorize("author", "local", "run", ["capture", "inspect", "replay"], ["source"]);
  const denied = vault.authorize("guest", "local", "run", ["inspect", "replay"]);
  const invoke = async () => ({ model: "fixture", content: "synthetic" });
  vault.install("local", invoke);
  await vault.capture(grant, { invocationId: "private" }, { ...request, api_key: "private" }, invoke);
  const opaque = vault.captureId(grant, "private");
  assert.equal(vault.inspect(opaque, grant).fidelity, "opaque");
  assert.throws(() => vault.prepare(opaque, grant), /complete unexpired/);
  await vault.capture(grant, { invocationId: "source", sources: [{
    id: "source", version: "v1", expires_at: 110, value_digest: digest("source"),
  }] }, request, invoke);
  const sourced = vault.captureId(grant, "source");
  assert.throws(() => vault.prepare(sourced, denied), /expired or unauthorized source/);
  const plan = vault.prepare(sourced, grant);
  vault.revokeSource("source", "v1");
  await assert.rejects(vault.execute(plan, grant), /expired or unauthorized source/);
  await vault.capture(grant, { invocationId: "hosted" }, { ...request, tools: [{ type: "web_search" }] }, invoke);
  await assert.rejects(vault.execute(vault.prepare(vault.captureId(grant, "hosted"), grant), grant), /without tools/);
});

test("ambiguous source and slot identities are rejected before the native call", async () => {
  const vault = new ProviderReplayVault(() => 100);
  const grant = vault.authorize("author", "local", "run", ["capture", "inspect"], ["source"]);
  let calls = 0;
  const invoke = async () => { calls++; return { model: "fixture" }; };
  const source = { id: "source", version: "v1", expires_at: 110, value_digest: digest("source") };
  for (const intent of [
    { editable: ["/messages/0/content", "/messages/0/content"] },
    // An omitted occurrence means the first one.
    { sources: [source, { ...source, occurrence: 1, value_digest: digest("other") }] },
  ]) {
    await assert.rejects(vault.capture(grant, { invocationId: "ambiguous", ...intent }, request, invoke), /ambiguous/);
  }
  assert.equal(calls, 0);
  await vault.capture(grant, { invocationId: "ambiguous", editable: ["/messages/0/content", "/temperature"],
    sources: [source, { ...source, occurrence: 2 }, { ...source, version: "v2" }] }, request, invoke);
  assert.equal(vault.inspect(vault.captureId(grant, "ambiguous"), grant).fidelity, "complete");
  await vault.capture(grant, { invocationId: "separator" }, { ...request, user: "Bearer\x1fvalue" }, invoke);
  assert.equal(vault.inspect(vault.captureId(grant, "separator"), grant).fidelity, "opaque");
});

test("shared capture fixture retains native tool links, explicit null and Unicode", async () => {
  const { readFile } = await import("node:fs/promises");
  const { normalizeCapturedRequest } = await import("../dist/index.js");
  const path = new URL("../../fixtures/provider-capture.json", import.meta.url);
  const fixture = JSON.parse(await readFile(path, "utf8"));
  assert.equal(digest(fixture.request), fixture.request_digest);
  const normalized = normalizeCapturedRequest(fixture.request);
  assert.deepEqual(normalized, fixture.normalized);
  assert.equal(digest(normalized), fixture.normalized_digest);
  fixture.request.messages[2].tool_call_id = "missing";
  assert.throws(() => normalizeCapturedRequest(fixture.request), /unique preceding call/);
});

test("credential text matches the shared Python cases", async () => {
  const { readFile } = await import("node:fs/promises");
  const cases = JSON.parse(await readFile(new URL("../../fixtures/private-text.json", import.meta.url), "utf8"));
  const vault = new ProviderReplayVault(() => 100);
  const grant = vault.authorize("author", "local", "run", ["capture", "inspect"], []);
  for (const [verdict, texts] of Object.entries(cases)) for (const [index, user] of texts.entries()) {
    const invocationId = `${verdict}-${index}`;
    await vault.capture(grant, { invocationId }, { ...request, user }, async () => ({ model: "fixture" }));
    assert.equal(vault.inspect(vault.captureId(grant, invocationId), grant).fidelity,
      verdict === "private" ? "opaque" : "complete", JSON.stringify(user));
  }
});

test("repeated credential prefixes are scanned in linear time", async () => {
  const vault = new ProviderReplayVault(() => 100);
  const grant = vault.authorize("author", "local", "run", ["capture"], []);
  const messages = Array(7).fill({ role: "user", content: "ask-".repeat(2_000) });
  const started = performance.now();
  for (let index = 0; index < 50; index++) {
    await vault.capture(grant, { invocationId: `run-${index}` }, { ...request, messages }, async () => ({ model: "fixture" }));
  }
  assert.ok(performance.now() - started < 1000);
});
