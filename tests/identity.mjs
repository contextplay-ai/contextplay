// Federated team acceptance checks with disposable keys, policy and PostgreSQL.
import assert from "node:assert/strict";
import {execFileSync, spawn} from "node:child_process";
import {generateKeyPairSync, randomBytes, randomUUID, sign} from "node:crypto";
import {once} from "node:events";
import {existsSync, mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync} from "node:fs";
import {join, resolve} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";

const root = mkdtempSync("/tmp/cpidentity-");
const cluster = join(root, "db");
const team = join(root, "team.yaml");
const config = join(root, "config.yaml");
const trustPath = join(root, "identity.yaml");
const grantsPath = join(root, "grants.yaml");
const objectDir = join(root, "objects");
const bin = resolve(process.env.CONTEXTPLAY_IDENTITY_TEST_BIN || "target/debug/contextplay");
const project = "studio";
const workflow = "platform/workflows/research";
const production = "channels/production/transitions";
const issuer = "https://issuer.example";
const audience = "contextplay";
const acr = "urn:mfa";
const stepUpSeconds = 120;
const client = "studio-browser";
const browser = {
  client_id: client,
  authorization_endpoint: issuer + "/authorize",
  token_endpoint: issuer + "/token",
  redirect_uri: "https://studio.example/auth/callback",
};
const author = {organization: "north-org", subject: "overlapping-subject", client_id: client};
const second = {...author, organization: "south-org"};
const drafter = {...author, subject: "draft-subject"};
const contributor = {...author, subject: "contributor-subject"};
const evaluator = {...author, subject: "evaluate-subject"};
const reviewer = {...author, subject: "review-subject"};
const publisher = {...author, subject: "publisher-subject"};
const viewer = {...author, subject: "viewer-subject"};
const runtime = {...author, subject: "workload-subject", client_id: "deployment-client"};
const key = () => randomBytes(32).toString("base64");
const env = {
  PATH: process.env.PATH,
  LC_ALL: "C",
  TMPDIR: root,
  CONTEXTPLAY_DB_URL: `host=${root} user=contextplay dbname=postgres`,
  CONTEXTPLAY_SIGNING_KEY: key(),
  CONTEXTPLAY_NORTH_KEY: key(),
  CONTEXTPLAY_SOUTH_KEY: key(),
};

const run = (command, ...args) => execFileSync(command, args, {
  env, encoding: "utf8", stdio: ["ignore", "pipe", "inherit"], timeout: 30000,
});
const sql = query => run("psql", "-XAt", "-v", "ON_ERROR_STOP=1",
  env.CONTEXTPLAY_DB_URL, "-c", query).trim();
const sqlString = value => "'" + String(value).replaceAll("'", "''") + "'";
const now = () => Math.floor(Date.now() / 1000);
const base64url = value => Buffer.from(JSON.stringify(value)).toString("base64url");
const scope = tenant => sqlString(JSON.stringify([tenant, project]));

function signer(kid) {
  const {privateKey, publicKey} = generateKeyPairSync("ed25519");
  return {kid, privateKey, public_key: Buffer.from(publicKey.export({format: "jwk"}).x,
    "base64url").toString("base64")};
}

const firstKey = signer("first-key");
const nextKey = signer("rotated-key");
const unrelatedKey = signer(firstKey.kid);
let activeKeys = [firstKey];
let signingKey = firstKey;
let disabled = [];
let revoked = [];
let cutoff = 0;

function writeTrust() {
  writeFileSync(trustPath + ".new", JSON.stringify({
    keys: activeKeys.map(({kid, public_key}) => ({kid, public_key})),
    disabled, revoked_jti: revoked, not_before: cutoff,
  }));
  renameSync(trustPath + ".new", trustPath);
}

function writeGrants({researchReviewer = true} = {}) {
  const actors = ["author", "drafter", "contributor", "evaluator", "reviewer", "publisher", "viewer", "runtime"];
  const grants = ["north", "south"].flatMap(tenant => ["@slides", "research"].map(name => ({
    tenant, project, workflow: name, region: "identity-local", expires_at: now() + 1200,
    actors: tenant === "north" && name === "research" && !researchReviewer
      ? actors.filter(actor => actor !== "reviewer") : actors,
  })));
  writeFileSync(grantsPath + ".new", JSON.stringify({grants}));
  renameSync(grantsPath + ".new", grantsPath);
}

function token(identity, overrides = {}, header = {}, signing = signingKey) {
  const claims = {
    iss: issuer, aud: audience, sub: identity.subject, org_id: identity.organization,
    client_id: identity.client_id, project, jti: randomUUID(), iat: now() - 1,
    exp: now() + 180, scope: "contextplay", ...overrides,
  };
  const input = base64url({typ: "at+jwt", alg: "EdDSA", kid: signing.kid, ...header}) +
    "." + base64url(claims);
  return input + "." + sign(null, Buffer.from(input), signing.privateKey).toString("base64url");
}

function fresh(identity, overrides = {}) {
  const issued = now() - 1;
  return token(identity, {acr, iat: issued, auth_time: issued, ...overrides});
}
const member = (actor, identity, roles, kind = "human") => ({actor, identity: {...identity, kind}, roles});
const authorRoles = ["viewer", "editor", "payload", "replay", "labeler", "reviewer"];
const reviewerRoles = ["viewer", "payload", "reviewer", "publisher", "eraser"];
const members = [
  member("author", author, authorRoles),
  member("drafter", drafter, ["viewer", "editor", "payload", "reviewer"]),
  member("contributor", contributor, ["viewer", "editor", "payload", "reviewer"]),
  member("evaluator", evaluator, ["viewer", "payload", "replay", "reviewer"]),
  member("reviewer", reviewer, reviewerRoles),
  member("publisher", publisher, ["publisher"]),
  member("viewer", viewer, ["viewer"]),
  // Deliberately combine a workload identity with a protected role to test step-up separately.
  member("runtime", runtime, ["runtime", "publisher"], "workload"),
];

let dbStarted = false;
let server;
let base;
let serverLog = "";

async function eventually(check, message) {
  const deadline = Date.now() + 15000;
  while (Date.now() < deadline) {
    if (check()) return;
    await sleep(30);
  }
  assert.fail(message);
}

async function launch() {
  serverLog = "";
  server = spawn(bin, ["--config", config, "serve", "--team", team, "--listen", "127.0.0.1:0"], {
    env, stdio: ["ignore", "ignore", "pipe"],
  });
  let ended = false;
  server.once("close", () => ended = true);
  server.stderr.on("data", text => serverLog += text);
  const address = /^ContextPlay at (http:\/\/127\.0\.0\.1:\d+)\r?\n/m;
  await eventually(() => address.test(serverLog) || ended, "Federated team server did not start");
  base = serverLog.match(address)?.[1];
}

async function start() {
  await launch();
  assert.ok(base, serverLog);
}

async function stop() {
  if (server?.exitCode === null && server.signalCode === null) {
    const stopped = once(server, "exit");
    server.kill();
    await stopped;
  }
}

function request(path, bearer, options = {}) {
  const {body, id = randomUUID(), timeout = 12000, routeProject = project} = options;
  const headers = new Headers();
  if (bearer !== undefined) headers.set("authorization", "Bearer " + bearer);
  if (body !== undefined) {
    headers.set("Idempotency-Key", id);
    headers.set("content-type", "application/json");
  }
  if (body?.expected_generation !== undefined) headers.set("If-Match", String(body.expected_generation));
  return fetch(base + `/v1/projects/${routeProject}/${path}`, {
    method: body === undefined ? "GET" : "POST", body: JSON.stringify(body), headers,
    signal: AbortSignal.timeout(timeout),
  });
}

async function api(path, bearer, {status = 200, code, ...options} = {}) {
  const response = await request(path, bearer, options);
  const data = await response.json();
  assert.equal(response.status, status, `${path}: ${JSON.stringify(data)}`);
  if (code !== undefined) assert.equal(data.code, code, path);
  if (code === "STEP_UP_REQUIRED") {
    const challenge = response.headers.get("www-authenticate") ?? "";
    assert.match(challenge, /^Bearer\b/);
    assert.match(challenge, /error="insufficient_user_authentication"/);
    assert.ok(challenge.includes(`acr_values="${acr}"`));
    assert.ok(challenge.includes(`max_age="${stepUpSeconds}"`));
  }
  return data;
}

const unauthorized = {status: 401, code: "UNAUTHORIZED"};
const forbidden = {status: 403, code: "FORBIDDEN"};
const stepUp = {status: 401, code: "STEP_UP_REQUIRED"};
const unavailableSource = {status: 403, code: "SOURCE_DENIED"};
const workerArgs = ["--config", config, "worker", "--team", team, "--once"];
const worker = () => run(bin, ...workerArgs);
const enqueue = (bearer, id, options = {}) => api("jobs", bearer, {body: {scope: "prompt"}, id,
  status: 202, ...options});

async function checkTokens() {
  const response = await fetch(base + "/v1/auth/config", {signal: AbortSignal.timeout(12000)});
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), {issuer, audience, project, step_up_acr: acr,
    step_up_seconds: stepUpSeconds, browser});

  const wrongClaims = [
    {iss: "https://other.example"}, {aud: "another-service"}, {aud: [audience, "another-service"]},
    {org_id: "unmapped-org"}, {org_id: undefined}, {sub: "unmapped-subject"}, {sub: undefined},
    {client_id: "another-app"}, {jti: undefined}, {project: "other-project"}, {scope: "elsewhere"},
    {iat: now() + 60}, {iat: now() - 500}, {exp: now() - 5}, {exp: now() + 500},
    {nbf: now() + 60},
  ];
  const expires = now() + 180;
  const bearer = token(author, {exp: expires});
  const [jwtHeader, , signature] = bearer.split(".");
  const modified = [jwtHeader, base64url({sub: "unmapped-subject"}), signature].join(".");
  const invalid = [undefined, "invalid", modified, ...wrongClaims.map(claims => token(author, claims)),
    token(author, {}, {typ: "JWT"}), token(author, {}, {alg: "none"}),
    token(author, {}, {kid: "unknown"}), token(author, {}, {}, unrelatedKey)];
  for (const rejected of invalid) await api("workspace", rejected, unauthorized);

  assert.deepEqual((await api("workspace", bearer)).team, {tenant: "north", actor: "author", roles: authorRoles});
  assert.deepEqual((await api("workspace", token(second))).team,
    {tenant: "south", actor: "author", roles: authorRoles});
  const session = bearer => fetch(base + "/v1/auth/session", {
    headers: {authorization: "Bearer " + bearer}, signal: AbortSignal.timeout(12000),
  });
  const browserSession = await session(bearer);
  assert.equal(browserSession.status, 200);
  assert.match(browserSession.headers.get("cache-control"), /\bno-store\b/);
  assert.deepEqual(await browserSession.json(), {tenant: "north", project, actor: "author", expires_at: expires});
  assert.equal((await session(token(runtime))).status, 401);
  const crossProject = await api("workspace", bearer, {routeProject: "other-project", ...forbidden});
  assert.doesNotMatch(JSON.stringify(crossProject), /overlapping-subject|north-org/);

  const metadata = await api("platform/workflows", token(viewer));
  assert.equal(metadata.items[0]?.id, "research");
  assert.equal(metadata.items[0].manifest, undefined);
  await api(workflow, token(viewer), forbidden);
  await api("operations", bearer, forbidden);
  await enqueue(token(reviewer), "wrong-role", forbidden);
  await api("workspace", token(runtime), forbidden);
  const resolution = await api(workflow + "/resolve", token(runtime), {
    body: {environment: "production", cohort_key: "synthetic-group"},
  });
  assert.equal(resolution.attestation.payload.tenant, "north");
  assert.equal(resolution.attestation.payload.actor, "runtime");
}

async function checkPolicyAndKeys() {
  const old = token(author);
  const rotated = token(author, {}, {alg: "Ed25519"}, nextKey);
  await api("workspace", rotated, unauthorized);
  activeKeys = [firstKey, nextKey];
  writeTrust();
  await api("workspace", old);
  await api("workspace", rotated);
  activeKeys = [nextKey];
  signingKey = nextKey;
  writeTrust();
  await api("workspace", old, unauthorized);
  await api("workspace", rotated);

  const beforeCutoff = token(author, {iat: now() - 30});
  cutoff = now() - 5;
  writeTrust();
  await api("workspace", beforeCutoff, unauthorized);
  const active = token(author);
  renameSync(trustPath, trustPath + ".held");
  await api("workspace", active, unauthorized);
  writeFileSync(trustPath, "malformed: [");
  await api("workspace", active, unauthorized);
  writeTrust();
  await api("workspace", active);

  renameSync(grantsPath, grantsPath + ".held");
  await api("workspace", active, unavailableSource);
  await api(workflow, active, unavailableSource);
  renameSync(grantsPath + ".held", grantsPath);
  await api(workflow, active);
}

async function checkApprovals() {
  const bearer = token(author);
  const cloneBody = {instruction: "Write a short title.", include_audience: false};
  const original = await api("drafts", token(drafter), {body: cloneBody});
  const clone = await api("drafts", bearer, {body: {draft_id: original.id}});
  const duplicate = await api("drafts", token(contributor), {body: cloneBody});
  assert.notEqual(clone.id, original.id);
  assert.equal(clone.revision, original.revision);
  assert.equal(duplicate.revision, original.revision);
  const cloned = await api("versions", bearer, {body: {draft_id: clone.id}});
  const cloneEvidence = await api("evaluations", token(evaluator), {body: {revision: cloned.revision}});

  const question = await api("drafts", token(drafter), {
    body: {instruction: "Write a question.", include_audience: false},
  });
  const questionEvidence = await api("evaluations", token(evaluator), {body: {draft_id: question.id}});
  const savedQuestion = await api("versions", bearer, {body: {revision: questionEvidence.revision}});
  assert.equal(savedQuestion.revision, question.revision);
  assert.notEqual(cloned.revision, savedQuestion.revision);
  assert.equal(cloneEvidence.passed, 3);
  assert.equal(questionEvidence.passed, 3);

  const lineageCases = [[drafter, cloneEvidence], [contributor, cloneEvidence], [drafter, questionEvidence]];
  const draftReviewPermissions = [];
  for (const [identity, evidence] of lineageCases) {
    const workspace = await api("workspace", token(identity));
    draftReviewPermissions.push(workspace.pending_reviews.find(item => item.evidence_id === evidence.id)?.can_approve);
  }
  assert.deepEqual(draftReviewPermissions, [false, false, false],
    "Original and identical draft authors must remain ineligible after cloning or saving by revision");
  for (const [identity, evidence] of lineageCases) {
    await api("approvals", fresh(identity), {status: 409, code: "INVALID_REVIEW", body: {
      evidence_id: evidence.id, revision: evidence.revision, expected_generation: 1,
    }});
  }
  const independentWorkspace = await api("workspace", token(reviewer));
  assert.ok([cloneEvidence, questionEvidence].every(evidence => independentWorkspace.pending_reviews
    .some(item => item.evidence_id === evidence.id && item.can_approve === true)));
  await api("channels/staging/manifest", bearer, {status: 404});

  const body = {instruction: "Write a short title."};
  const draft = await api("drafts", token(drafter), {body});
  const verdict = await api("evaluations", token(evaluator), {body});
  assert.equal(verdict.passed, 3);
  const approval = {evidence_id: verdict.id, revision: verdict.revision, expected_generation: 1};
  const requestOptions = {body: approval, id: "exact-approval"};
  const promotion = {body: {...approval, action: "promote"}};
  const invalidReview = {status: 409, code: "INVALID_REVIEW"};
  const pending = async identity => (await api("workspace", token(identity))).pending_reviews
    .find(item => item.evidence_id === verdict.id);
  assert.equal((await pending(reviewer)).can_approve, false);
  await api("approvals", fresh(reviewer), {...requestOptions, ...invalidReview});
  const version = await api("versions", bearer, {body: {draft_id: draft.id}});
  assert.equal(version.revision, verdict.revision);
  assert.equal((await pending(reviewer)).can_approve, true);
  await api("approvals", token(reviewer), {...requestOptions, ...stepUp});
  await api("approvals", fresh(reviewer, {auth_time: now() - stepUpSeconds - 1}), {...requestOptions, ...stepUp});
  await api("approvals", fresh(reviewer, {acr: "urn:low"}), {...requestOptions, ...stepUp});
  await api(workflow + "/revoke", token(reviewer), {body: {expected_generation: 0}, ...stepUp});
  await api(workflow + "/erase", token(reviewer), {body: {}, ...stepUp});
  await api(production, fresh(runtime), {...promotion, ...stepUp});
  for (const identity of [author, drafter, evaluator]) {
    assert.equal((await pending(identity)).can_approve, false);
    await api("approvals", fresh(identity), {...requestOptions, ...invalidReview});
  }
  const steppedUp = fresh(reviewer);
  assert.equal((await api("approvals", steppedUp, requestOptions)).reviewer, "reviewer");
  await api("approvals", token(reviewer), {...requestOptions, ...stepUp});
  assert.equal((await api("channels/staging/manifest", bearer)).payload.revision, verdict.revision);

  disabled = [{organization: reviewer.organization, subject: reviewer.subject}];
  writeTrust();
  await api("approvals", steppedUp, {...requestOptions, ...unauthorized});
  await api("channels/staging/manifest", bearer, {status: 404});
  await api(production, fresh(publisher), {...promotion, status: 409, code: "APPROVAL_REQUIRED"});
  assert.equal((await api("channels/production/manifest", bearer)).payload.generation, 1);
  disabled = [];
  writeTrust();
  await api("channels/staging/manifest", bearer, {status: 404});
  await api(production, fresh(publisher), {...promotion, status: 409, code: "APPROVAL_REQUIRED"});
  await api("approvals", fresh(reviewer), {body: approval});
  assert.equal((await api("channels/staging/manifest", bearer)).payload.revision, verdict.revision);
  assert.equal((await api("channels/production/manifest", bearer)).payload.generation, 1);
}

async function checkRegisteredApprovals() {
  const authorToken = token(author);
  const current = (await api(workflow, authorToken)).default_version;
  const prompt = "Separate observations from assumptions.";
  const candidate = await api(workflow + "/versions", authorToken, {body: {
    parent_version: current, context: {analysis: {analyze: {system_prompt: prompt}}},
  }});
  assert.equal(candidate.actor, "author");
  const dataset = (split, query) => api(workflow + "/datasets", authorToken, {body: {
    name: "identity-" + split, split,
    cases: [{id: split, group: split, input: {query}, checks: [{path: "/report", contains: "Separate observations"}]}],
  }});
  const dev = await dataset("development", "battery storage");
  const holdout = await dataset("holdout", "heat pumps");
  const experiment = await api(workflow + "/experiments", token(evaluator), {body: {
    baseline: current, scope: "workflow", dataset: dev.id, holdout: holdout.id,
    dimensions: [{path: "/analysis/analyze/system_prompt", values: [prompt]}],
  }});
  assert.equal(experiment.winner_version, candidate.id);
  assert.equal(experiment.evidence.claim.holdout, holdout.id);
  assert.equal(experiment.holdout.metrics.quality, 1);

  const approve = environment => ({environment, experiment: experiment.id, decision: "approve"});
  const review = (bearer, body, options = {}) => api(workflow + "/reviews", bearer, {body, ...options});
  const transition = (bearer, body, options = {}) => api(workflow + "/transitions", bearer, {body, ...options});
  const policyDenied = {status: 403, code: "POLICY_DENIED"};
  const reviewKey = "research-staging-approval";
  const stagedApproval = approve("staging");
  await review(fresh(viewer), stagedApproval, forbidden);
  await review(token(reviewer), stagedApproval, {...stepUp, id: reviewKey});
  const selfCandidate = await review(fresh(author), stagedApproval, policyDenied);
  assert.match(selfCandidate.message, /candidate author/i);
  const selfExperiment = await review(fresh(evaluator), stagedApproval, policyDenied);
  assert.match(selfExperiment.message, /experiment author/i);
  const reviewed = await review(fresh(reviewer), stagedApproval, {id: reviewKey});
  assert.equal(reviewed.reviewer, "reviewer");
  assert.equal(reviewed.version, candidate.id);
  const releaseReview = await review(fresh(reviewer), approve("production"));
  await review(token(reviewer), stagedApproval, {...stepUp, id: reviewKey});

  const stage = {action: "stage", environment: "staging", expected_generation: 0, review: reviewed.id};
  await transition(fresh(author), stage, forbidden);
  await transition(token(publisher), stage, stepUp);
  await transition(fresh(runtime), stage, stepUp);
  assert.equal((await transition(fresh(publisher), stage)).version, candidate.id);
  const allocation = await transition(fresh(publisher), {
    action: "canary", environment: "production", expected_generation: 0, review: releaseReview.id, percent: 90,
  });
  assert.equal(allocation.version, current);
  assert.equal(allocation.canary.version, candidate.id);
  let promotion = {action: "promote", environment: "production", expected_generation: 1, review: releaseReview.id};

  const runtimeToken = token(runtime);
  const resolvePin = (body, options = {}) => api(workflow + "/resolve", runtimeToken, {body, ...options});
  const staging = {environment: "staging"};
  let staged = await resolvePin(staging);
  assert.equal(staged.version, candidate.id);
  let canary;
  let cohort;
  async function resolveCanary(generation) {
    for (let n = 0; n < 12; n++) {
      cohort = {environment: "production", cohort_key: `reviewer-check-${generation}-${n}`};
      canary = await resolvePin(cohort);
      if (canary.canary) break;
    }
    assert.equal(canary.canary, true, "Could not resolve a canary cohort");
    assert.equal(canary.version, candidate.id);
  }
  await resolveCanary(allocation.generation);

  async function checkWithdrawnReviewer(reviewerDenial) {
    await review(fresh(reviewer), stagedApproval, {...reviewerDenial, id: reviewKey});
    await resolvePin(staging, policyDenied);
    const next = await resolvePin(cohort);
    assert.equal(next.canary, false);
    assert.equal(next.version, current);
    await transition(fresh(publisher), promotion, policyDenied);
    for (const [request, old] of [[staging, staged], [cohort, canary]]) {
      const lease = await resolvePin({...request, pin_id: old.pin_id});
      assert.equal(lease.version, candidate.id);
      assert.equal(lease.pin_id, old.pin_id);
      assert.equal(lease.expires_at, old.expires_at);
    }
    const environments = await api(workflow + "/environments", authorToken);
    const state = environments.items.find(item => item.id === "production");
    assert.equal(state.version, current);
    assert.equal(state.generation, promotion.expected_generation);
  }

  try {
    disabled = [{organization: reviewer.organization, subject: reviewer.subject}];
    writeTrust();
    await checkWithdrawnReviewer(unauthorized);
    disabled = [];
    writeTrust();
    await resolvePin(staging, policyDenied);
    const stable = await resolvePin(cohort);
    assert.equal(stable.canary, false);
    assert.equal(stable.version, current);
    await transition(fresh(publisher), promotion, policyDenied);

    const environments = (await api(workflow + "/environments", authorToken)).items;
    const stagedGeneration = environments.find(item => item.id === "staging").generation;
    const reset = await transition(fresh(publisher), {
      action: "rollback", environment: "production", expected_generation: allocation.generation, version: current,
    });
    assert.equal(reset.version, current);
    assert.equal(reset.canary, null);
    const renewedStage = await review(fresh(reviewer), stagedApproval);
    assert.notEqual(renewedStage.id, reviewed.id);
    const stagedAgain = await transition(fresh(publisher), {
      ...stage, expected_generation: stagedGeneration, review: renewedStage.id,
    });
    assert.equal(stagedAgain.version, candidate.id);
    staged = await resolvePin(staging);
    assert.equal(staged.version, candidate.id);

    const renewedRelease = await review(fresh(reviewer), approve("production"));
    assert.notEqual(renewedRelease.id, releaseReview.id);
    const canaryAgain = await transition(fresh(publisher), {
      action: "canary", environment: "production", expected_generation: reset.generation,
      review: renewedRelease.id, percent: 90,
    });
    assert.equal(canaryAgain.canary.version, candidate.id);
    promotion = {...promotion, expected_generation: canaryAgain.generation, review: renewedRelease.id};
    await resolveCanary(canaryAgain.generation);
    writeGrants({researchReviewer: false});
    assert.equal((await api("workspace", token(reviewer))).team.actor, "reviewer");
    await checkWithdrawnReviewer(unavailableSource);
    writeGrants();
    await resolvePin(staging, policyDenied);
    const afterGrantRestore = await resolvePin(cohort);
    assert.equal(afterGrantRestore.canary, false);
    assert.equal(afterGrantRestore.version, current);
    await transition(fresh(publisher), promotion, policyDenied);
  } finally {
    disabled = [];
    writeTrust();
    writeGrants();
  }
}

async function checkTenantIsolation() {
  const northToken = token(author);
  const southToken = token(second);
  const sharedKey = "same-actor-and-key";
  const north = await enqueue(northToken, sharedKey);
  const south = await enqueue(southToken, sharedKey);
  assert.notEqual(north.id, south.id);
  await enqueue(northToken, "capacity-exceeded", {status: 429, code: "QUEUE_FULL"});
  assert.deepEqual(await enqueue(token(author), sharedKey), north);
  assert.deepEqual(await enqueue(token(second), sharedKey), south);
  const unknown = {status: 404, code: "NOT_FOUND"};
  await api("jobs/" + north.id, southToken, unknown);
  await api("jobs/" + north.id + "/events", southToken, unknown);
  await api("jobs/" + north.id + "/cancel", southToken, {body: {}, ...unknown});
  worker();
  worker();
  assert.equal((await api("jobs/" + north.id, northToken)).state, "complete");
  assert.equal((await api("jobs/" + south.id, southToken)).state, "complete");
  const northObject = sql(`SELECT object_id FROM cp_projects WHERE scope=${scope("north")}`);
  const southObject = sql(`SELECT object_id FROM cp_projects WHERE scope=${scope("south")}`);
  assert.match(northObject, /^[a-f0-9-]{36}$/);
  assert.match(southObject, /^[a-f0-9-]{36}$/);
  const northFile = join(objectDir, northObject);
  const encrypted = readFileSync(northFile);
  const storageError = {status: 500, code: "STORAGE_ERROR"};
  try {
    writeFileSync(northFile, readFileSync(join(objectDir, southObject)));
    await api("workspace", northToken, storageError);
  } finally {
    writeFileSync(northFile, encrypted);
  }

  // Put ciphertext from the other tenant under a valid local job ID and receipt key.
  const northJob = `scope=${scope("north")} AND id=${sqlString(north.id)}`;
  const southJob = `scope=${scope("south")} AND id=${sqlString(south.id)}`;
  const northReceipt = `scope=${scope("north")} AND request_key=${sqlString(sharedKey)}`;
  const southReceipt = `scope=${scope("south")} AND request_key=${sqlString(sharedKey)}`;
  const result = sql(`SELECT encode(result,'hex') FROM cp_jobs WHERE ${northJob}`);
  const receipt = sql(`SELECT encode(response,'hex') FROM cp_requests WHERE ${northReceipt}`);
  assert.match(result, /^[a-f0-9]+$/);
  assert.match(receipt, /^[a-f0-9]+$/);
  try {
    sql(`UPDATE cp_jobs SET result=(SELECT result FROM cp_jobs WHERE ${southJob}) WHERE ${northJob}`);
    await api("jobs/" + north.id, northToken, storageError);
    sql(`UPDATE cp_requests SET response=(SELECT response FROM cp_requests WHERE ${southReceipt}) WHERE ${northReceipt}`);
    await enqueue(northToken, sharedKey, storageError);
  } finally {
    sql(`UPDATE cp_jobs SET result=decode('${result}','hex') WHERE ${northJob};
      UPDATE cp_requests SET response=decode('${receipt}','hex') WHERE ${northReceipt}`);
  }
  assert.deepEqual(await enqueue(northToken, sharedKey), north);
  assert.deepEqual(await enqueue(southToken, sharedKey), south);
}

async function checkQueuedIdentity() {
  const submitter = token(author);
  const job = await enqueue(submitter, "offboard-before-claim");
  disabled = [{organization: author.organization, subject: author.subject}];
  writeTrust();
  await enqueue(submitter, "offboard-before-claim", unauthorized);
  await api("workspace", token(second));
  worker();
  const offboarded = await api("jobs/" + job.id, token(reviewer));
  assert.equal(offboarded.state, "failed");
  assert.equal(offboarded.result.code, "ACCESS_REVOKED");
  disabled = [];
  writeTrust();

  const expires = now() + 4;
  const shortLived = token(author, {exp: expires});
  const expiring = await enqueue(shortLived, "expires-before-claim");
  await eventually(() => now() > expires, "Test access token did not expire");
  await api("jobs/" + expiring.id, shortLived, unauthorized);
  worker();
  const expired = await api("jobs/" + expiring.id, token(author));
  assert.equal(expired.state, "failed");
  assert.equal(expired.result.code, "ACCESS_REVOKED");
  const jobReceipts = [job, expiring].map(job => sqlString("job-" + job.id)).join(",");
  assert.equal(sql(`SELECT count(*) FROM cp_requests WHERE request_key IN (${jobReceipts})`), "0");
}

async function checkRevocationDuringPublication() {
  const jti = "revoke-while-running";
  const credential = token(author, {jti});
  const idempotencyKey = "running-job-receipt";
  const job = await enqueue(credential, idempotencyKey);
  const pointer = () => sql(`SELECT object_id FROM cp_projects WHERE scope=${scope("north")}`);
  const previous = pointer();
  const stream = await request("jobs/" + job.id + "/events", credential, {timeout: 25000});
  assert.equal(stream.status, 200);
  assert.match(stream.headers.get("content-type"), /^text\/event-stream/);
  const reader = stream.body.getReader();
  const decoder = new TextDecoder();
  let progress = "";
  async function readState(state) {
    while (!progress.includes(`"state":"${state}"`)) {
      const part = await reader.read();
      assert.equal(part.done, false, `Job stream ended before ${state}`);
      progress += decoder.decode(part.value, {stream: true});
    }
  }

  let locker;
  let release;
  let workerDone;
  try {
    await readState("queued");
    sql(`CREATE FUNCTION block_identity_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF NEW.request_key = ${sqlString("job-" + job.id)} THEN
          PERFORM pg_advisory_xact_lock(724280);
        END IF;
        RETURN NEW;
      END $$;
      CREATE TRIGGER block_identity_receipt BEFORE INSERT ON cp_requests
        FOR EACH ROW EXECUTE FUNCTION block_identity_receipt()`);
    locker = spawn("psql", ["-XAt", "-v", "ON_ERROR_STOP=1", env.CONTEXTPLAY_DB_URL], {
      env, stdio: ["pipe", "pipe", "inherit"],
    });
    release = once(locker, "exit");
    let ready = "";
    locker.stdout.on("data", output => ready += output);
    locker.stdin.write("BEGIN;\nSELECT pg_advisory_xact_lock(724280);\nSELECT 'ready';\n");
    await eventually(() => ready.includes("ready"), "Could not lock the publication barrier");
    const attempt = spawn(bin, workerArgs, {env, stdio: ["ignore", "ignore", "inherit"]});
    workerDone = once(attempt, "exit");
    await eventually(() => sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event='advisory' " +
      "AND query LIKE 'INSERT INTO cp_requests%'") === "1", "Worker did not reach the receipt barrier");
    await readState("running");
    revoked = [...revoked, jti];
    writeTrust();
    await enqueue(credential, idempotencyKey, unauthorized);
    await api("jobs/" + job.id, credential, unauthorized);
    await api("jobs/" + job.id + "/events", credential, unauthorized);
    // The lease is still running. The stream must close even without a database state change.
    for (let part = await reader.read(); !part.done; part = await reader.read()) {
      progress += decoder.decode(part.value, {stream: true});
    }
    assert.doesNotMatch(progress, /"state":"(?:failed|complete)"|revoke-while-running|overlapping-subject/);
    assert.equal(sql(`SELECT state FROM cp_jobs WHERE id=${sqlString(job.id)}`), "running");
  } finally {
    try {
      if (locker && !locker.stdin.destroyed) locker.stdin.end("COMMIT;\n\\q\n");
      if (release) assert.equal((await release)[0], 0);
      if (workerDone) assert.equal((await workerDone)[0], 0);
    } finally {
      sql("DROP TRIGGER IF EXISTS block_identity_receipt ON cp_requests; DROP FUNCTION IF EXISTS block_identity_receipt()");
      await reader.cancel().catch(() => {});
    }
  }
  const following = token(author);
  const failed = await api("jobs/" + job.id, following);
  assert.equal(failed.state, "failed");
  assert.equal(failed.result.code, "ACCESS_REVOKED");
  assert.equal(pointer(), previous);
  assert.equal(sql(`SELECT count(*) FROM cp_requests WHERE request_key=${sqlString("job-" + job.id)}`), "0");
  assert.equal((await enqueue(following, idempotencyKey)).id, job.id);
  await api("workspace", token(second));
}

function checkDenialAudit() {
  const entries = JSON.parse(sql("SELECT coalesce(json_agg(cp_denials),'[]') FROM cp_denials"));
  const matching = (tenant, actor, action, code) => entries.filter(row =>
    row.scope === JSON.stringify([tenant, project]) && row.actor === actor && row.action === action && row.code === code);
  assert.ok(matching("north", "reviewer", "write", "STEP_UP_REQUIRED").length > 0);
  assert.ok(matching("north", "viewer", "read", "FORBIDDEN").length > 0);
  assert.ok(matching("north", "author", "read", "SOURCE_DENIED").length > 0);
  assert.equal(matching("south", "author", "read", "JOB_ACCESS_DENIED").length, 2);
  assert.equal(matching("south", "author", "write", "JOB_ACCESS_DENIED").length, 1);
  assert.equal(matching("north", "author", "read", "STORAGE_ERROR").length, 2);
  assert.equal(matching("north", "author", "write", "STORAGE_ERROR").length, 1);
  assert.doesNotMatch(JSON.stringify(entries),
    /overlapping-subject|north-org|review-subject|revoke-while-running|same-actor-and-key|at\+jwt/);
}

async function checkOrganizationBinding() {
  await stop();
  const original = readFileSync(team, "utf8");
  const altered = JSON.parse(original);
  altered.tenants[0].members = [member("different-actor", {...author, organization: "new-org"}, authorRoles)];
  writeFileSync(team, JSON.stringify(altered));
  await launch();
  assert.equal(base, undefined, "Server accepted a different organization for an existing tenant");
  assert.notEqual(server.exitCode, 0);
  assert.match(serverLog, /project cannot be reassigned to another organization/i);
  writeFileSync(team, original);
  await start();
  assert.equal((await api("workspace", token(author))).team.tenant, "north");
  assert.equal((await api("workspace", token(second))).team.tenant, "south");
}

try {
  // Keep the additional passing bundles distinct without changing the default Slides fixture.
  const appConfig = readFileSync("config.yaml", "utf8")
    .replace("research: workflows/research.yaml", "research: " + JSON.stringify(resolve("workflows/research.yaml")))
    .replace("executable: .venv/bin/python", "executable: " + JSON.stringify(resolve(".venv/bin/python")))
    .replace("pythonpath: sdk/python", "pythonpath: " + JSON.stringify(resolve("sdk/python")))
    .replace('brief: "Text styles: Tips", audience: beginners', 'brief: "Artist pens: Tips", audience: artist')
    .replace('brief: "Chart labels: Tips", audience: beginners', 'brief: "Artist ink: Tips", audience: artist')
    .replace('brief: "Font size: Tips", audience: beginners', 'brief: "Artist paper: Tips", audience: artist');
  writeFileSync(config, appConfig);
  writeTrust();
  writeGrants();
  writeFileSync(team, JSON.stringify({
    database_env: "CONTEXTPLAY_DB_URL", signing_key_env: "CONTEXTPLAY_SIGNING_KEY",
    region: "identity-local", source_grants: "grants.yaml", objects: "objects",
    manifest_seconds: 300, review_seconds: 3600, lease_seconds: 60, poll_ms: 100,
    queue: {outstanding_jobs: 1},
    federation: {issuer, audience, trust: "identity.yaml", max_token_seconds: 300,
      step_up_acr: acr, step_up_seconds: stepUpSeconds, browser},
    tenants: [
      {name: "north", key_env: "CONTEXTPLAY_NORTH_KEY", members},
      {name: "south", key_env: "CONTEXTPLAY_SOUTH_KEY", members: [member("author", second, authorRoles)]},
    ],
  }));
  run("initdb", "-U", "contextplay", "-D", cluster, "-A", "trust", "--no-locale", "-E", "UTF8");
  const pgLog = join(root, "postgres.log");
  try {
    run("pg_ctl", "-D", cluster, "-l", pgLog, "-o",
      `-k ${root} -c listen_addresses='' -c shared_buffers=16MB`, "-w", "start");
  } catch (error) {
    throw new Error(existsSync(pgLog) ? readFileSync(pgLog, "utf8") : "PostgreSQL startup failed", {cause: error});
  }
  dbStarted = true;
  await start();
  await checkTokens();
  await checkPolicyAndKeys();
  await checkApprovals();
  await checkRegisteredApprovals();
  await checkTenantIsolation();
  await checkQueuedIdentity();
  await checkRevocationDuringPublication();
  checkDenialAudit();
  await checkOrganizationBinding();
  console.log("Federation passed · signed access, step-up, tenant isolation, revocation, job and receipt fences");
} finally {
  await stop();
  if (dbStarted) run("pg_ctl", "-D", cluster, "-m", "fast", "-w", "stop");
  rmSync(root, {recursive: true, force: true});
}
