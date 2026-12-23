import assert from "node:assert/strict";
import { generateKeyPairSync, sign } from "node:crypto";
import { test } from "node:test";
import { canonical, digest, PlatformAuthority, verifyPlatformAttestation } from "../dist/index.js";

const manifest = {
  format:1,id:"compose",output_agent:"editor",
  entry_schema:{type:"object",required:["query"],properties:{query:{type:"string",minLength:1}},additionalProperties:false},
  models:{offline:{provider:"offline",name:"standard"}},
  agents:[
    {id:"source",output_schema:{type:"object",required:["claim"],properties:{claim:{type:"string"}}},
      calls:[{id:"read",context:{user_prompt:"Read {{ entry.query }}",model:{id:"offline"}},offline_output:{claim:"evidence"}}]},
    {id:"editor",depends_on:["source"],calls:[{id:"revise",offline_output:{answer:"ok"},context:{
      system_prompt:"Keep Unicode and cite evidence.",user_prompt:"{{ upstream.source.claim }}",
      few_shot:[{user:"Synthetic example",assistant:"Synthetic response"}],
      rag:{query:"{{ entry.query }}",top_k:1,min_score:1,chunks:[
        {id:"wrong",document:"manual",version:"v1",text:"Airport"},
        {id:"right",document:"manual",version:"v2",text:"STRASSE handbook"},
      ]},
      memory:[{key:"short",version:"v1",text:"Prefer concise answers."}],
      tools:[{name:"lookup",description:"Local fixture",parameters:{type:"object"}}],
      history:[{role:"assistant",content:[{type:"text",text:"Prior result"}]}],
      output_schema:{type:"object",required:["answer"],properties:{answer:{type:"string"}}},
      model:{id:"offline"},context_window:{max_tokens:2048},
    }}]},
  ],
};

const facts = {entry:{query:"Straße"},upstream:{source:{claim:"Prior evidence"}}};
const hash = "a".repeat(64);

function issuer() {
  const crypto = generateKeyPairSync("ed25519");
  const key = crypto.publicKey.export({type:"spki",format:"der"}).subarray(-32).toString("base64");
  const scope = {tenant:"sandbox",project:"studio",workflow:manifest.id,environment:"production",
    workflowDigest:digest(manifest),cohortKey:"steady"};
  const attest = (kind, record, now = 100, actor = "author", cohort = scope.cohortKey) => {
    const payload = {format:1,tenant:scope.tenant,project:scope.project,workflow:scope.workflow,kind,actor,
      issued_at:now,expires_at:now+30,record,cohort_key:cohort};
    return {attestation:{payload,signature:sign(null,Buffer.from(canonical(payload)),crypto.privateKey).toString("base64")}};
  };
  const pin = (generation, mutable = {}, now = 100) => attest("resolve",{
    generation,environment:"production",pin_id:`test-${generation}`,version:String(generation).repeat(64),
    workflow_digest:scope.workflowDigest,canary:false,evidence:null,policy_digest:hash,worker_digest:hash,
    issued_at:now,expires_at:now+30,context:{},...mutable,
  },now);
  const revoke = version => attest("revoke",{environment:"production",workflow_digest:scope.workflowDigest,version,
    state:{id:"production",generation:2},generation:2,actor:"publisher"},100,"publisher",null);
  return {key,scope,pin,revoke,attest};
}

test("local rendering covers context dimensions, provenance and fail-closed schema checks", () => {
  const {key,scope,pin} = issuer();
  const authority = new PlatformAuthority(scope,key);
  authority.install(pin(0,{context:{editor:{revise:{upstream:{source:{claim:"Approved substitution"}}}}}}),101);
  authority.run(({render}) => {
    const result = render(manifest,"editor","revise",facts,101);
    assert.deepEqual(result.transport.messages.map(x=>x.role),["system","user","assistant","user","user","assistant","user"]);
    assert.equal(result.transport.messages.at(-1).content,"Approved substitution");
    assert.match(result.transport.messages[3].content,/STRASSE handbook/);
    assert.equal(result.provenance.retrieval.candidates[0].id,"right");
    assert.equal(result.provenance.reads.at(-1).origin,"explicit_substitution");
    assert.equal(result.provenance.reads.at(-1).digest,digest("Approved substitution"));
    assert.equal(result.provenance.request_digest,digest(result.transport));
    assert.equal(result.estimatedTokens,Buffer.byteLength(canonical(result.transport)));
    assert.deepEqual(result.transport.format,manifest.agents[1].calls[0].context.output_schema);
    assert.throws(()=>render(manifest,"editor","revise",{entry:{query:123}},101),/schema/);
    assert.throws(()=>render(manifest,"editor","revise",{...facts,upstream:{source:{claim:123}}},101),/upstream/);
    assert.throws(()=>render({...manifest,models:{} },"editor","revise",facts,101),/manifest/);
  },{now:101});
});

test("asynchronous nested pins, scoped signatures and revocation after process hand-off", async () => {
  const {key,scope,pin,revoke,attest} = issuer();
  const authority = new PlatformAuthority(scope,key);
  const recipient = new PlatformAuthority(scope,key);
  const original = authority.install(pin(0),101);
  const changed = original.export();
  changed.payload.record.context = {editor:{revise:{system_prompt:"TAMPER"}}};
  assert.throws(()=>authority.install(changed,101),/signature/);
  const crossCohort = attest("resolve",original.export().payload.record,100,"author","other");
  assert.throws(()=>authority.install(crossCohort,101),/cohort/);
  const crossTenant = new PlatformAuthority({...scope,tenant:"different"},key);
  assert.throws(()=>crossTenant.install(original.export(),101),/scope/);
  await authority.run(async ({pin:selected}) => {
    authority.install(pin(1),101);
    await Promise.resolve();
    authority.run(({pin:nested})=>assert.equal(nested.version,selected.version),{now:101});
    assert.throws(()=>authority.run(()=>null,{envelope:authority.resolve(101).export(),now:101}),/nested/);
    recipient.run(({render}) => {
      assert.equal(render(manifest,"editor","revise",facts,101).transport.messages.at(-1).content,"Prior evidence");
      recipient.observeRevocation(revoke(selected.version),101);
      assert.throws(()=>render(manifest,"editor","revise",facts,101),/revoked/);
    },{envelope:selected.export(),now:101});
  },{now:101});
  assert.equal(authority.resolve(101).generation,1);
  assert.throws(()=>authority.install(pin(0),101),/regressed/);
  assert.throws(()=>authority.install(pin(1,{version:hash}),101),/reused/);
  assert.throws(()=>authority.resolve(130),/expired/);
});

test("refresh is coalesced and receipt claims remain bound to their canonical evidence", async () => {
  const {key,scope,pin,attest} = issuer();
  const authority = new PlatformAuthority(scope,key);
  let refreshes = 0;
  const fetch = async () => { refreshes++; return pin(0,{},Math.floor(Date.now()/1000)); };
  const [first,second] = await Promise.all([authority.refreshFrom(fetch),authority.refreshFrom(fetch)]);
  assert.equal(first,second);
  assert.equal(refreshes,1);
  const claim = {workflow_digest:scope.workflowDigest,candidate:hash,baseline:hash,dataset:hash,holdout:hash,
    worker_digest:hash,policy_digest:hash,expires_at:130};
  const evidence = {claim,digest:digest(claim)};
  const signed = attest("experiments",evidence,100,"author",null);
  assert.deepEqual(verifyPlatformAttestation(signed,scope,key,{kinds:["experiments"],now:101}).record,evidence);
  assert.throws(()=>verifyPlatformAttestation(signed,scope,key,{now:101}),/kind/);
  const mismatched = attest("experiments",{claim:{...claim,baseline:"b".repeat(64)},digest:evidence.digest});
  assert.throws(()=>verifyPlatformAttestation(mismatched,scope,key,{kinds:["experiments"],now:101}),/evidence/);
});

test("authenticated background invalidations renew leases without stale replay", async () => {
  const {key,scope,pin,attest} = issuer();
  const authority = new PlatformAuthority(scope,key);
  const stamp = Math.floor(Date.now()/1000);
  const old = pin(1,{canary:true},stamp-2);
  const stable = pin(1,{pin_id:"fresh-stable",version:"b".repeat(64)},stamp);
  const first = authority.install(old);
  const offline = async () => { throw new Error("registry offline"); };
  await assert.rejects(authority.syncInvalidations(offline,offline),/offline/);
  assert.equal(authority.resolve(),first);
  const review = {workflow:"compose",kind:"reviews",environment:"staging",generation:4,cursor:"9007199254740993"};
  let pageCalls = 0;
  const readPages = async cursor => {
    pageCalls++;
    if (cursor === "0") return {items:[review],next_cursor:review.cursor,more:true};
    return {items:[],next_cursor:cursor,more:false};
  };
  const stale = async () => old;
  const [one,two] = await Promise.allSettled([
    authority.syncInvalidations(readPages,stale),authority.syncInvalidations(readPages,stale),
  ]);
  for (const result of [one,two]) assert.match(result.reason.message,/reused release lease/);
  assert.equal(pageCalls,2);
  assert.equal(authority.invalidationCursor,review.cursor);
  assert.throws(()=>authority.resolve(),/requires authenticated/);
  assert.throws(()=>authority.install(stable),/requires authenticated/);
  assert.equal((await authority.syncInvalidations(readPages,async()=>stable)).version,"b".repeat(64));

  const signed = attest("revoke",{workflow_digest:scope.workflowDigest,environment:"production",
    actor:"publisher",generation:2,version:"b".repeat(64),state:{id:"production",generation:2}},stamp,"publisher",null);
  const notice = {...signed,workflow:"compose",kind:"revoke",environment:"production",generation:2,cursor:"9007199254740994"};
  const readRevocation = async()=>({items:[notice],next_cursor:notice.cursor,more:false});
  await authority.run(async ({render})=>{
    notice.attestation.payload.record.version = "c".repeat(64);
    await assert.rejects(authority.syncInvalidations(readRevocation,offline),/signature/);
    assert.equal(authority.invalidationCursor,review.cursor);
    notice.attestation.payload.record.version = "b".repeat(64);
    await assert.rejects(authority.syncInvalidations(readRevocation,offline),/offline/);
    assert.throws(()=>render(manifest,"editor","revise",facts),/revoked/);
  });

  const erased = {workflow:"compose",kind:"erase",environment:null,generation:null,cursor:"9007199254740995"};
  const readErasure = async()=>({items:[erased],next_cursor:erased.cursor,more:false});
  assert.equal(await authority.syncInvalidations(readErasure,offline),undefined);
  assert.throws(()=>authority.accept(old),/erased/);
});

test("watcher stops after cancellation and preserves an unexpired cached pin", async () => {
  const {key,scope,pin} = issuer();
  const authority = new PlatformAuthority(scope,key);
  const pinned = authority.install(pin(0,{},Math.floor(Date.now()/1000)));
  const controller = new AbortController();
  const errors = [];
  const fail = async () => { throw new Error("registry offline"); };
  await authority.watch(fail,fail,{signal:controller.signal,onError:error=>{
    errors.push(error.message);
    controller.abort();
  }});
  assert.deepEqual(errors,["registry offline"]);
  assert.equal(authority.resolve(),pinned);
  await assert.rejects(authority.watch(fail,fail,{signal:new AbortController().signal,renewWithin:-1}),/renewWithin/);
});

for (const [environment, canary] of [["staging",false],["production",true]]) {
  test(`same-generation ${environment} review fences cached resolutions during an outage`, async () => {
    const {key,scope,pin} = issuer();
    const authority = new PlatformAuthority({...scope,environment},key);
    const stamp = Math.floor(Date.now()/1000);
    const original = pin(1,{environment,canary},stamp-1);
    const cached = authority.install(original);
    let signalStarted;
    let resume;
    const started = new Promise(resolve=>{ signalStarted = resolve; });
    const release = new Promise(resolve=>{ resume = resolve; });
    const pending = authority.refreshFrom(async()=>{ signalStarted(); await release; return original; });
    const checked = assert.rejects(pending,/requires authenticated revalidation/);
    await started;

    const notices = async cursor => cursor === "0" ? {
      items:[{workflow:"compose",environment,generation:1,kind:"reviews",cursor:"1"}],next_cursor:"1",more:false,
    } : {items:[],next_cursor:cursor,more:false};
    const outage = async () => { throw new Error("authority unavailable after same-generation review"); };
    await authority.run(async ({pin:ongoing})=>{
      await assert.rejects(authority.syncInvalidations(notices,outage),/authority unavailable/);
      assert.throws(()=>authority.resolve(),/requires authenticated revalidation/);
      assert.equal(ongoing,cached);
    });
    resume();
    await checked;

    await assert.rejects(authority.syncInvalidations(notices,async()=>original),/older or reused release lease/);
    assert.throws(()=>authority.resolve(),/requires authenticated revalidation/);
    const verified = await authority.syncInvalidations(notices,async()=>pin(1,{
      environment,canary:false,pin_id:"fresh-after-review",
    },stamp));
    assert.equal(verified.generation,1);
    assert.equal(verified.export().payload.record.pin_id,"fresh-after-review");
  });
}
