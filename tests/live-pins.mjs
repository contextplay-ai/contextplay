// Verify live team registry receipts and print the registered request for parity.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { PlatformAuthority } from "../sdk/typescript/dist/index.js";

const { workflow, trust, resolve, revocation } = JSON.parse(readFileSync(0, "utf8"));
const scope = {tenant:"sandbox",project:"studio",workflow:"research",environment:"production",
  workflowDigest:workflow.discovery.workflow_digest,cohortKey:"group-1"};
const authority = new PlatformAuthority(scope,trust);
const first = authority.install(resolve);
assert.equal(first.generation,0);
assert.equal(first.version,workflow.default_version);
const peer = new PlatformAuthority(scope,trust);
const output = await peer.run(async run => {
  const inputs = {entry:{query:"battery storage"}};
  const built = run.render(workflow.manifest,"research","gather",inputs);
  if ("cursor" in revocation) {
    await assert.rejects(peer.syncInvalidations(
      async () => ({items:[revocation],next_cursor:revocation.cursor,more:false}),
      async () => { throw new Error("revoked version has no replacement"); },
    ),/no replacement/);
    assert.equal(peer.invalidationCursor,revocation.cursor);
  } else {
    peer.observeRevocation(revocation);
  }
  assert.throws(() => run.render(workflow.manifest,"research","gather",inputs),/revoked/);
  return {transport:built.transport,normalized:built.normalized,provenance:built.provenance};
},{envelope:first.export()});
process.stdout.write(JSON.stringify(output));
