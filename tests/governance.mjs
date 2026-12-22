// Governed releases against an isolated PostgreSQL cluster and an offline worker.
import assert from "node:assert/strict";
import {execFileSync, spawn, spawnSync} from "node:child_process";
import {createHash, createPrivateKey, createPublicKey, randomBytes, randomUUID} from "node:crypto";
import {once} from "node:events";
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from "node:fs";
import {join, resolve} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";

const root = mkdtempSync("/tmp/cpgovernance-");
const cluster = join(root, "db");
const team = join(root, "team.yaml");
const config = join(root, "config.yaml");
const catalog = join(root, "research.yaml");
const catalogBytes = readFileSync("workflows/research.yaml", "utf8");
const unrelatedCatalog = join(root, "unrelated.yaml");
const unrelatedBytes = catalogBytes.replace(/^id: research$/m, "id: unrelated")
  .replace("system_prompt: Identify the evidence, finding and limitation.",
    'system_prompt: {"$include": "style"}')
  + "\nfragments:\n  style: Identify the evidence, finding and limitation.\ncomponent_ids:\n  style: editorial-style\n";
const bin = process.env.CONTEXTPLAY_GOVERNANCE_BIN || "target/debug/contextplay";
const flow = "platform/workflows/research/";
const binding = "research/analysis/analyze";
const key = () => randomBytes(32).toString("base64");
const env = {
  ...process.env,
  CONTEXTPLAY_DB_URL: "host=" + root + " user=contextplay dbname=postgres",
  CONTEXTPLAY_SIGNING_KEY: key(),
  CONTEXTPLAY_SANDBOX_KEY: key(),
};
for (const setting of ["CONFIG", "URL", "TOKEN", "OLLAMA_ENDPOINT", "PLANNER_PYTHON_NATIVE"]) {
  delete env["CONTEXTPLAY_" + setting];
}
const tokens = {};
const members = Object.entries({
  author: ["editor", "replay", "labeler", "reviewer", "binding_owner", "security_reviewer"],
  observer: [],
  reviewer: ["reviewer"],
  publisher: ["publisher"],
  binding_owner: ["binding_owner", "data_owner"],
  unrelated_owner: ["binding_owner"],
  data_owner: ["data_owner"],
  security_reviewer: ["security_reviewer"],
  service_owner: ["service_owner", "reviewer"],
  secondary_reviewer: ["reviewer"],
  on_call: ["publisher", "on_call", "reviewer"],
  runtime: ["runtime"],
  monitor: ["operator"],
}).map(([actor, roles]) => {
  const token_env = "CONTEXTPLAY_GOVERNANCE_" + actor.toUpperCase();
  tokens[actor] = env[token_env] = key();
  const member = {actor, token_env, roles: ["viewer", "payload", ...roles]};
  if (actor === "author" || actor === "binding_owner") member.owns_bindings = [binding];
  if (actor === "unrelated_owner") member.owns_bindings = ["research/writing/draft", "unrelated/analysis/analyze"];
  return member;
});
const reviewerRevocation = process.argv.includes("--reviewer-revocation");
const teamConfig = {
  database_env: "CONTEXTPLAY_DB_URL",
  signing_key_env: "CONTEXTPLAY_SIGNING_KEY",
  objects: join(root, "objects"),
  manifest_seconds: 300,
  review_seconds: 3600,
  lease_seconds: 60,
  poll_ms: 500,
  tenants: [{name: "sandbox", key_env: "CONTEXTPLAY_SANDBOX_KEY", members}],
  objectives: {enabled: true},
  governance: {enabled: !reviewerRevocation, followup_seconds: 86400, exception_seconds: reviewerRevocation ? 0 : 3600},
};
const appConfig = readFileSync("config.yaml", "utf8")
  .replace("web_dir: web/dist", "web_dir: " + JSON.stringify(resolve("web/dist")))
  .replace("research: workflows/research.yaml",
    "research: " + JSON.stringify(catalog) + "\n    unrelated: " + JSON.stringify(unrelatedCatalog))
  .replace("executable: .venv/bin/python", "executable: " + JSON.stringify(resolve(".venv/bin/python")))
  .replace("pythonpath: sdk/python", "pythonpath: " + JSON.stringify(resolve("sdk/python")))
  .replace("seed_demo_invocation: true", "seed_demo_invocation: false")
  .replace("    enabled: false", "    enabled: true")
  .replace("    min_samples: 20", "    min_samples: 1")
  .replace("allowed_edit_paths: []", 'allowed_edit_paths: ["/*/*/system_prompt", "/*/*/memory", "/*/*/few_shot", "/*/*/history"]');

const run = (file, ...args) => execFileSync(file, args, {
  env, encoding: "utf8", stdio: ["ignore", "pipe", "inherit"], timeout: 60000,
});

let dbStarted = false;
let server;
let priorServer;
let poller;
let base;
async function stop(child = server) {
  if (child && child.exitCode === null && child.signalCode === null) {
    const exited = once(child, "exit");
    child.kill();
    await exited;
  }
}

async function start(settings = teamConfig, expectStartup = true) {
  await stop();
  writeFileSync(team, JSON.stringify(settings));
  let log = "";
  let launchError;
  server = spawn(bin, ["--config", config, "serve", "--team", team, "--listen", "127.0.0.1:0"], {
    env, stdio: ["ignore", "ignore", "pipe"],
  });
  server.on("error", error => { launchError = error; });
  server.stderr.on("data", chunk => { log += chunk; });
  const until = Date.now() + 10000;
  while (Date.now() < until && !launchError && server.exitCode === null) {
    const url = log.match(/http:\/\/127\.0\.0\.1:\d+/)?.[0];
    if (url) {
      assert.ok(expectStartup, "Governed database started with governance disabled");
      base = url + "/v1/projects/studio/" + flow;
      return;
    }
    await sleep(40);
  }
  if (launchError) throw launchError;
  assert.ok(!expectStartup && server.exitCode > 0, "Team server failed to reach expected state: " + log);
  assert.match(log, /governance/i);
}

async function request(actor, path, body, status = 200, id = randomUUID(), endpoint = base) {
  const response = await fetch(path ? endpoint + path : endpoint.slice(0, -1), {
    method: body === undefined ? "GET" : "POST",
    body: JSON.stringify(body),
    headers: {
      authorization: "Bearer " + tokens[actor], "Idempotency-Key": id, "content-type": "application/json",
      ...(Number.isInteger(body?.expected_generation) ? {"If-Match": String(body.expected_generation)} : {}),
    },
    signal: AbortSignal.timeout(60000),
  });
  const reply = await response.json();
  const expected = Array.isArray(status) ? status : [status];
  assert.ok(expected.includes(response.status),
    actor + " " + path + " expected " + expected + ", got " + response.status + " " + JSON.stringify(reply));
  return reply;
}

const browserEngine = process.env.CONTEXTPLAY_GOVERNANCE_BROWSER;
function browserAction(actor, operation, body, options = {}) {
  const output = execFileSync(process.env.PLAYWRIGHT_PYTHON || "python3", ["web/tests/governance_browser.py"], {
    env: {...env, CONTEXTPLAY_GOVERNANCE_BROWSER_FIXTURE: JSON.stringify({
      engine: browserEngine, origin: new URL(base).origin, flow: base, token: tokens[actor],
      operation, body, ...options,
    })}, encoding: "utf8", timeout: 60000, stdio: ["ignore", "pipe", "inherit"],
  });
  return JSON.parse(output);
}

fixture: try {
  run("initdb", "-U", "contextplay", "-D", cluster, "-A", "trust", "--no-locale", "-E", "UTF8");
  run("pg_ctl", "-D", cluster, "-l", join(root, "postgres.log"), "-o",
    "-k " + root + " -c listen_addresses='' -c shared_buffers=16MB", "-w", "start");
  dbStarted = true;
  writeFileSync(config, appConfig);
  writeFileSync(catalog, catalogBytes);
  writeFileSync(unrelatedCatalog, unrelatedBytes);
  await start();
  if (!reviewerRevocation) {
    writeFileSync(catalog, catalogBytes + "\n# Changed after binding, before initial registration.\n");
    const mutatedCatalog = await request("author", "", undefined, 403, randomUUID(), base.replace("research/", ""));
    assert.equal(mutatedCatalog.code, "POLICY_DENIED");
    writeFileSync(catalog, catalogBytes);
  }
  const research = await request("author", "");
  const baseline = research.default_version;
  if (!reviewerRevocation) {
    const imported = await request("author", "", {id: "governance-untrusted", manifest: {
      ...research.manifest, id: "governance-untrusted",
    }}, 200, randomUUID(), base.replace("research/", ""));
    assert.equal(imported.trusted_catalog, false);
    const untrusted = await request("runtime", "resolve", {environment: "production"}, 403,
      randomUUID(), base.replace("research/", "governance-untrusted/"));
    assert.equal(untrusted.code, "POLICY_DENIED");
  }
  const dataset = (split, query) => request("author", "datasets", {
    name: "synthetic-" + split, split,
    cases: [{
      id: split + "-1", group: split + "-1", input: {query},
      checks: [{path: "/report", contains: query}],
    }],
  });
  const dev = await dataset("development", "battery storage");
  const selection = await dataset("selection", "grid storage");
  const holdout = await dataset("holdout", "heat pumps");
  const study = dimension => ({
    baseline, scope: "workflow", dataset: dev.id,
    selection: selection.id, holdout: holdout.id, max_calls: 64,
    dimensions: [dimension], objectives: [{metric: "quality", direction: "maximize"}],
  });
  async function evaluate(dimension, value) {
    const result = await request("author", "optimize", study({
      path: "/analysis/analyze/" + dimension, values: [value],
    }));
    assert.ok(result.evidence, "Study did not create release-eligible evidence: " + JSON.stringify(result));
    assert.equal(result.holdout.metrics.quality, 1);
    return result;
  }

  const routine = await evaluate("system_prompt", "Separate observations from assumptions.");
  if (reviewerRevocation) {
    const reviewBody = {experiment:routine.id,environment:"staging",decision:"approve",expected_generation:0};
    const earlier = await request("reviewer", "reviews", reviewBody);
    assert.equal(earlier.federated, undefined);
    const stage = {environment:"staging",action:"stage",expected_generation:0,review:earlier.id};
    const noReviewer = {...teamConfig,tenants:teamConfig.tenants.map(tenant => ({
      ...tenant,members:tenant.members.map(member => member.actor === "reviewer"
        ? {...member,roles:member.roles.filter(role => role !== "reviewer")} : member),
    }))};
    await start(noReviewer);
    await request("reviewer", "reviews", reviewBody, 403);
    assert.equal((await request("publisher", "transitions", stage, [403, 422])).code,"POLICY_DENIED");
    assert.equal((await request("publisher", "environments")).items.find(item => item.id === "staging")?.generation ?? 0,0);
    const noMember = {...noReviewer,tenants:noReviewer.tenants.map(tenant => ({
      ...tenant,members:tenant.members.filter(member => member.actor !== "reviewer"),
    }))};
    await start(noMember);
    await request("reviewer", "reviews", reviewBody, 401);
    assert.equal((await request("publisher", "transitions", stage, [403, 422])).code,"POLICY_DENIED");
    await start(teamConfig);
    assert.equal((await request("publisher", "transitions", stage, [403, 422])).code,"POLICY_DENIED");
    const fresh = await request("secondary_reviewer", "reviews", reviewBody);
    assert.equal((await request("publisher", "transitions", {...stage,review:fresh.id})).generation,1);
    console.log("Static registered reviewer revocation blocked an earlier review after restart");
    break fixture;
  }
  const data = await evaluate("memory", []);
  const shared = await evaluate("few_shot", []);
  assert.equal(new Set([routine.id, data.id, shared.id]).size, 3);
  const plan = {
    compatibility_plan: "Keep the registered output contract and roll back the version if assertions regress.",
    purpose: "Limit retained synthetic context.",
    data_flow: "Synthetic fixture to offline analysis prompt.",
    destination: "Offline registered worker.",
    permissions: "Restricted to the sandbox workflow.",
    isolation_test: "Checked that the fixture has no external destination.",
    rollback_test: "Checked that the existing manifest accepts the baseline binding.",
  };
  const sharedPlan = {compatibility_plan: plan.compatibility_plan};
  const duties = ["binding_owner", "data_owner", "security_reviewer", "service_owner"];
  const review = (experiment, environment, expected_generation, extra = {}) => ({
    experiment: experiment.id, environment, expected_generation, decision: "approve", ...extra,
  });
  const signoff = (experiment, duty, evidencePlan, expected_generation = 0) => ({
    ...review(experiment, "staging", expected_generation), duty, plan: evidencePlan,
  });
  const transition = (action, environment, expected_generation, extra = {}) => ({
    action, environment, expected_generation, ...extra,
  });
  const deny = async (actor, path, body, code = "POLICY_DENIED") => {
    const denied = await request(actor, path, body, code === "STALE_GENERATION" ? [409, 412] : [403, 422]);
    assert.equal(denied.code, code);
  };

  if (browserEngine) browserAction("author", "scopes", {});
  await deny("author", "reviews", review(routine, "staging", 0));
  await deny("binding_owner", "signoffs", signoff(routine, "binding_owner", sharedPlan));
  await deny("author", "signoffs", signoff(shared, "binding_owner", sharedPlan));
  await deny("unrelated_owner", "signoffs", signoff(shared, "binding_owner", sharedPlan));
  await deny("reviewer", "reviews", review(shared, "staging", 0, {plan: sharedPlan}));
  const sharedSignoffBody = signoff(shared, "binding_owner", sharedPlan);
  const ownerResponse = browserEngine ? browserAction("binding_owner", "signoffs", sharedSignoffBody) : null;
  const sharedReceipt = ownerResponse?.key ?? randomUUID();
  const owner = ownerResponse?.result ?? await request("binding_owner", "signoffs", sharedSignoffBody, 200, sharedReceipt);
  assert.equal(owner.change_class, "shared");
  assert.equal(owner.duty, "binding_owner");
  assert.deepEqual(await request("binding_owner", "signoffs", sharedSignoffBody, 200, sharedReceipt), owner);
  await deny("reviewer", "reviews", review(shared, "staging", 0, {
    plan: {compatibility_plan: "A different compatibility plan."},
  }));
  const sharedReviewBody = review(shared, "staging", 0, {plan: sharedPlan});
  const sharedReview = browserEngine ? browserAction("reviewer", "reviews", sharedReviewBody).result
    : await request("reviewer", "reviews", sharedReviewBody);
  assert.equal(sharedReview.change_class, "shared");
  assert.deepEqual(sharedReview.signoffs, [owner.id]);
  await request("binding_owner", "signoffs", {...sharedSignoffBody, decision: "reject"});
  await deny("publisher", "transitions", transition("stage", "staging", 0, {review: sharedReview.id}));

  await deny("reviewer", "reviews", review(data, "staging", 0, {plan}));
  await deny("binding_owner", "signoffs", signoff(data, "binding_owner", sharedPlan));
  const stagedReview = await request("reviewer", "reviews", review(routine, "staging", 0));
  assert.equal(stagedReview.change_class, "routine");
  assert.deepEqual(stagedReview.signoffs, []);
  const productionReview = await request("reviewer", "reviews", review(routine, "production", 0));
  const stage = transition("stage", "staging", 0, {review: stagedReview.id});
  const canary = transition("canary", "production", 0, {review: productionReview.id, percent: 50});
  const promote = generation => transition("promote", "production", generation, {review: productionReview.id});
  await deny("publisher", "transitions", canary);
  if (browserEngine) {
    const stale = browserAction("secondary_reviewer", "reviews", {...review(routine, "staging", 0), decision:"reject"}, {
      status:[409, 412], before_submit: {operation:"transitions", body:stage, token:tokens.publisher, key:randomUUID()},
    });
    assert.equal(stale.result.code, "STALE_GENERATION");
  } else {
    assert.equal((await request("publisher", "transitions", stage)).version, stagedReview.version);
  }
  await deny("publisher", "transitions", promote(0));

  const canaryReceipt = randomUUID();
  const [allocation, concurrentReceipt] = await Promise.all([
    request("publisher", "transitions", canary, 200, canaryReceipt),
    request("publisher", "transitions", canary, 200, canaryReceipt),
  ]);
  assert.deepEqual(concurrentReceipt, allocation);
  assert.equal(allocation.generation, 1);
  assert.equal(allocation.canary.version, productionReview.version);
  assert.deepEqual(await request("publisher", "transitions", canary, 200, canaryReceipt), allocation);
  await deny("publisher", "transitions", canary, "STALE_GENERATION");
  await deny("publisher", "transitions", promote(1));

  const arms = new Map();
  for (let index = 0; index < 64 && arms.size < 2; index++) {
    const cohort_key = "governance-fixture-" + index;
    const pin = await request("runtime", "resolve", {environment: "production", cohort_key});
    assert.equal(typeof pin.canary, "boolean");
    assert.equal(pin.generation, 1);
    assert.equal(pin.version, pin.canary ? productionReview.version : baseline);
    arms.set(pin.canary, {pin, cohort_key});
  }
  assert.equal(arms.size, 2);
  for (const {pin, cohort_key} of arms.values()) {
    await request("runtime", "telemetry", {
      environment: "production", generation: pin.generation, pin_id: pin.pin_id,
      sample_id: randomUUID(), cohort_key,
      metrics: {error: false, latency_ms: 10, cost_usd: 0.01, quality: 1, violation: false},
    });
  }
  // Use the actual governed outbox, the runtime's installed pin and a fresh
  // resolution after promotion. One eligible process must acknowledge once.
  const project = base.replace(flow, "");
  const signal = ({acknowledgement}) => request("runtime", "runtime/research/acknowledgements",
    {acknowledgement}, 200, randomUUID(), project);
  const distribution = async () => (await request("monitor", "operations",
    undefined, 200, randomUUID(), project)).objectives.distribution.updates;
  assert.deepEqual(await signal(arms.get(true).pin), {recorded:true});
  const live = await request("publisher", "transitions", promote(1));
  assert.equal(live.version, productionReview.version);
  assert.equal(live.generation, 2);
  assert.equal(live.canary, null);
  const waiting = (await distribution())[0];
  assert.deepEqual([waiting.generation, waiting.eligible, waiting.pending], [2,1,1]);
  const updated = await request("runtime", "resolve", {environment: "production"});
  assert.equal(updated.version, live.version);
  assert.deepEqual(await signal(updated), {recorded:true});
  assert.deepEqual(await signal(updated), {recorded:false});
  const rejectBody = {...review(shared, "staging", 1), decision:"reject"};
  const rejected = browserEngine ? browserAction("secondary_reviewer", "reviews", rejectBody).result
    : await request("secondary_reviewer", "reviews", rejectBody);
  assert.equal(rejected.decision, "reject");
  const received = (await distribution())[0];
  assert.deepEqual([received.generation, received.eligible, received.acknowledged], [2,1,1]);
  console.log("Governed promotion acknowledgement passed");

  const rollback = transition("rollback", "production", 2, {
    version: baseline, incident: "INC-123",
    health: {error_rate: 0.2, latency_ms: 123, observed_at: Math.floor(Date.now() / 1000)},
  });
  await deny("publisher", "transitions", rollback);
  await deny("on_call", "transitions", transition("rollback", "production", 2, {version: baseline}));
  const rollbackResponse = browserEngine ? browserAction("on_call", "transitions", rollback) : null;
  const rollbackReceipt = rollbackResponse?.key ?? randomUUID();
  const restored = rollbackResponse?.result ?? await request("on_call", "transitions", rollback, 200, rollbackReceipt);
  assert.equal(restored.version, baseline);
  assert.equal(restored.generation, 3);
  assert.equal(restored.pending_followups.length, 1);
  const [incidentId] = restored.pending_followups;
  await start();
  assert.deepEqual(await request("on_call", "transitions", rollback, 200, rollbackReceipt), restored);

  const signoffs = [];
  const dataReviewBody = review(data, "staging", 1, {plan});
  for (const duty of duties.filter(duty => duty !== "data_owner")) {
    const result = await request(duty, "signoffs", signoff(data, duty, plan, 1));
    assert.equal(result.change_class, "data");
    assert.equal(result.duty, duty);
    signoffs.push(result.id);
  }
  await deny("reviewer", "reviews", dataReviewBody);
  await request("binding_owner", "signoffs", signoff(data, "data_owner", plan, 1));
  await deny("reviewer", "reviews", dataReviewBody);
  const dataOwner = await request("data_owner", "signoffs", signoff(data, "data_owner", plan, 1));
  signoffs.push(dataOwner.id);
  await deny("service_owner", "reviews", dataReviewBody);
  const dataReview = browserEngine ? browserAction("reviewer", "reviews", dataReviewBody, {signed_plan:dataOwner.id}).result
    : await request("reviewer", "reviews", dataReviewBody);
  assert.equal(dataReview.change_class, "data");
  assert.deepEqual([...dataReview.signoffs].sort(), signoffs.sort());
  const nextStage = transition("stage", "staging", 1, {review: dataReview.id});
  await deny("publisher", "transitions", nextStage);

  const followup = {incident_id: incidentId, notes: "Checked the restored release and recorded the cause."};
  await deny("observer", "followups", followup, "FORBIDDEN");
  await deny("on_call", "followups", followup);
  if (browserEngine) browserAction("secondary_reviewer", "followups", followup);
  else await request("secondary_reviewer", "followups", followup);
  const dataStage = browserEngine ? browserAction("publisher", "transitions", nextStage).result
    : await request("publisher", "transitions", nextStage);
  assert.equal(dataStage.version, dataReview.version);
  assert.equal(dataStage.generation, 2);
  await deny("binding_owner", "signoffs", signoff(data, "binding_owner", plan, 1), "STALE_GENERATION");
  assert.equal((await request("runtime", "resolve", {environment: "staging"})).version, dataStage.version);
  await request("binding_owner", "signoffs", {
    ...signoff(data, "binding_owner", plan, 2), decision: "reject",
  });
  await deny("runtime", "resolve", {environment: "staging"});
  assert.ok((await request("reviewer", "incidents")).items.some(item => item.id === incidentId));
  assert.ok((await request("reviewer", "followups")).items.length);
  assert.ok((await request("reviewer", "signoffs")).items.some(item => item.id === owner.id));

  const decisionsBeforeRevoke = await request("reviewer", "decisions");
  const previousCanary = arms.get(true);
  const pinned = {
    environment: "production", pin_id: previousCanary.pin.pin_id, cohort_key: previousCanary.cohort_key,
  };
  assert.equal((await request("runtime", "resolve", pinned)).version, live.version);
  const revoke = {
    environment: "production", expected_generation: 3, version: live.version,
    reason: "Synthetic incident replay check.", incident: "INC-124",
    health: {error_rate: 0.2, latency_ms: 123, observed_at: Math.floor(Date.now() / 1000)},
  };
  await deny("publisher", "revoke", revoke);
  writeFileSync(unrelatedCatalog, unrelatedBytes + "\n# Unregistered catalog changed outside this emergency scope.\n");
  const revoked = browserEngine ? browserAction("on_call", "revoke", revoke).result
    : await request("on_call", "revoke", revoke);
  writeFileSync(unrelatedCatalog, unrelatedBytes);
  assert.equal(revoked.generation, 4);
  assert.equal(revoked.state.version, baseline);
  assert.equal((await request("runtime", "resolve", pinned, 422)).code, "VERSION_REVOKED");

  // Audit digests use canonical JSON. All record values are ASCII and use
  // exact integers, so sorted keys and JSON.stringify match JCS for this fixture.
  const canonical = value => {
    if (Array.isArray(value)) return "[" + value.map(canonical).join(",") + "]";
    if (value !== null && typeof value === "object") {
      return "{" + Object.keys(value).sort().map(key => JSON.stringify(key) + ":" + canonical(value[key])).join(",") + "}";
    }
    return JSON.stringify(value);
  };
  const sha256 = value => createHash("sha256").update(canonical(value)).digest("hex");
  const decisions = await request("reviewer", "decisions");
  const {items: audit, checkpoint} = decisions;
  assert.equal(audit.length, 20);
  for (const [index, entry] of audit.entries()) {
    const {digest, ...body} = entry;
    assert.equal(sha256(body), digest);
    assert.equal(entry.ordinal, audit.length - index);
    assert.equal(entry.parent, audit[index + 1]?.digest ?? null);
    assert.equal(entry.outcome, "committed");
    assert.match(entry.request_digest, /^[0-9a-f]{64}$/);
    assert.match(entry.policy_digest, /^[0-9a-f]{64}$/);
  }
  const canaryRecord = audit.find(entry => entry.action === "canary");
  assert.equal(canaryRecord.request_digest, sha256(sha256(["receipt", "publisher", canaryReceipt])));
  const rollbackRecord = audit.find(entry => entry.action === "rollback");
  assert.equal(rollbackRecord.actor, "on_call");
  assert.equal(rollbackRecord.before, live.version);
  assert.equal(rollbackRecord.after, baseline);
  const promoteRecord = audit.find(entry => entry.action === "promote");
  assert.equal(promoteRecord.evidence, routine.evidence.digest);
  const recorded = JSON.stringify(audit);
  for (const privateValue of [...Object.values(plan), rollback.incident, revoke.incident, followup.notes]) {
    assert.equal(recorded.includes(privateValue), false);
  }

  assert.equal(checkpoint.payload.count, audit.length);
  assert.equal(checkpoint.payload.head, audit[0].digest);
  const seed = Buffer.from(env.CONTEXTPLAY_SIGNING_KEY, "base64");
  const pkcs8Prefix = Buffer.from("302e020100300506032b657004220420", "hex");
  const privateKey = createPrivateKey({key: Buffer.concat([pkcs8Prefix, seed]), format: "der", type: "pkcs8"});
  const publicKey = createPublicKey(privateKey).export({format: "der", type: "spki"}).subarray(-32);
  env.TEST_GOV_PUBLIC = publicKey.toString("base64");
  const decisionFile = join(root, "decisions.json");
  const verifyArgs = ["scripts/verify_governance.py", decisionFile, "--tenant", "sandbox",
    "--project", "studio", "--workflow", "research", "--key-env", "TEST_GOV_PUBLIC"];
  const priorCheckpoint = join(root, "prior-checkpoint.json");
  writeFileSync(decisionFile, JSON.stringify(decisionsBeforeRevoke));
  writeFileSync(priorCheckpoint, run(".venv/bin/python", ...verifyArgs));
  writeFileSync(decisionFile, JSON.stringify(decisions));
  run(".venv/bin/python", ...verifyArgs, "--previous", priorCheckpoint);
  writeFileSync(decisionFile, JSON.stringify({...decisions, items: audit.slice(1)}));
  const truncated = spawnSync(".venv/bin/python", verifyArgs, {env, encoding: "utf8", timeout: 10000});
  assert.equal(truncated.error, undefined);
  assert.ok(truncated.status > 0, "Verifier accepted a truncated audit log");

  const [revocationId] = revoked.state.pending_followups;
  await request("secondary_reviewer", "followups", {
    incident_id: revocationId, notes: "Confirmed the revoked synthetic release can no longer be pinned.",
  });
  const registeredCall = research.manifest.agents.find(agent => agent.id === "analysis")
    .calls.find(call => call.id === "analyze");
  const dimension = {
    path: "/analysis/analyze/user_prompt",
    values: [registeredCall.context.user_prompt + " Summarize the exception fixture."],
  };
  const prohibited = study(dimension);
  await deny("author", "optimize", prohibited);

  const exception = {
    owner: "author", reason: "Assess a wording adjustment excluded by the standard edit allowlist.",
    exposure: "The registered synthetic research workflow only.",
    controls: "Keep the same approved inputs, offline model and workflow assertion checks.",
    environment: "production", expires_at: Math.floor(Date.now() / 1000) + 600,
    baseline, dimension,
  };
  for (const changes of [
    {owner: "reviewer"},
    {controls: ""},
    {expires_at: Math.floor(Date.now() / 1000) - 1},
    {expires_at: Math.floor(Date.now() / 1000) + 7200},
    {dimension: {path: "/analysis/analyze/tools", values: [[]]}},
    {dimension: {...dimension, values: ["Replace source binding with {{ entry.query }}."]}},
  ]) {
    await request("author", "exceptions", {...exception, ...changes}, [403, 422]);
  }
  const requested = await request("author", "exceptions", exception);
  const decision = {exception: requested.id, decision: "approve"};
  await deny("author", "exception-decisions", decision);
  const approved = await request("security_reviewer", "exception-decisions", decision);
  const exceptionStudy = {...prohibited, exception: approved.id};
  await deny("author", "optimize", {
    ...exceptionStudy,
    dimensions: [{...dimension, values: [registeredCall.context.user_prompt + " Altered wording."]}],
  });
  const exceptionResult = await request("author", "optimize", exceptionStudy);
  assert.ok(exceptionResult.evidence);
  assert.equal(exceptionResult.holdout.metrics.quality, 1);
  assert.ok(exceptionResult.evidence.claim.expires_at <= exception.expires_at);
  assert.equal(exceptionResult.evidence.claim.exception.decision, approved.id);
  assert.equal(exceptionResult.evidence.claim.exception.expires_at, exception.expires_at);
  const exceptionStaging = await request("reviewer", "reviews", review(exceptionResult, "staging", 2));
  assert.equal(exceptionStaging.change_class, "routine");
  const exceptionProduction = await request("reviewer", "reviews", review(exceptionResult, "production", 4));
  assert.equal(exceptionProduction.version, exceptionStaging.version);
  await deny("reviewer", "reviews", review(exceptionResult, "preproduction", 0));

  const queued = await request("author", "jobs", {operation: "optimize", request: exceptionStudy}, 202);
  assert.match(queued.id, /^[0-9a-f-]{36}$/);
  const job = () => request("author", "jobs/" + queued.id, undefined, 200, randomUUID(), base.replace(flow, ""));
  assert.equal((await job()).state, "queued");
  await request("security_reviewer", "exception-decisions", {...decision, decision: "reject"});
  await deny("author", "optimize", exceptionStudy);
  await deny("publisher", "transitions", transition("stage", "staging", 2, {review: exceptionStaging.id}));
  run(bin, "--config", config, "worker", "--team", team, "--once");
  const failed = await job();
  assert.equal(failed.state, "failed");
  assert.equal(failed.study_pages ?? 0, 0);
  assert.equal(failed.result.code, "POLICY_DENIED");
  assert.equal(failed.result.actual_calls, undefined);
  assert.equal(run("psql", "-XAt", "-v", "ON_ERROR_STOP=1", env.CONTEXTPLAY_DB_URL,
    "-c", "SELECT count(*) FROM cp_requests WHERE request_key='job-" + queued.id + "'").trim(), "0");

  // Put an exceptional release immediately behind a normal release in staging
  // so a revocation has to actively skip the exceptional fallback.
  const fallbackRequest = await request("author", "exceptions", exception);
  const fallbackDecision = {exception: fallbackRequest.id, decision: "approve"};
  const fallbackApproval = await request("security_reviewer", "exception-decisions", fallbackDecision);
  const exceptional = await request("author", "optimize", {...prohibited, exception: fallbackApproval.id});
  const exceptionalReview = await request("reviewer", "reviews", review(exceptional, "staging", 2));
  const exceptionalStage = await request("publisher", "transitions",
    transition("stage", "staging", 2, {review: exceptionalReview.id}));
  assert.equal(exceptionalStage.version, exceptional.evidence.claim.candidate);
  assert.equal((await request("runtime", "resolve", {environment: "staging"})).version, exceptionalStage.version);

  const ordinaryReview = await request("reviewer", "reviews", review(routine, "staging", exceptionalStage.generation));
  const ordinaryStage = await request("publisher", "transitions",
    transition("stage", "staging", exceptionalStage.generation, {review: ordinaryReview.id}));
  const incident = id => ({
    incident: id, health: {error_rate: 0.2, latency_ms: 123, observed_at: Math.floor(Date.now() / 1000)},
  });
  const ordinaryRevoked = await request("on_call", "revoke", {
    environment: "staging", expected_generation: ordinaryStage.generation, version: ordinaryStage.version,
    reason: "Exercise fallback across the staging release history.", ...incident("INC-125"),
  });
  assert.notEqual(ordinaryRevoked.state.version, exceptionalStage.version);
  assert.equal(ordinaryRevoked.state.version, dataStage.version);
  await request("secondary_reviewer", "followups", {
    incident_id: ordinaryRevoked.state.pending_followups[0], notes: "Checked the ordinary fallback release.",
  });
  await deny("on_call", "transitions", transition("rollback", "staging", ordinaryRevoked.generation, {
    version: exceptionalStage.version, ...incident("INC-126"),
  }));

  const catalogRollback = await request("on_call", "transitions",
    transition("rollback", "staging", ordinaryRevoked.generation, {version: baseline, ...incident("INC-127")}));
  assert.equal(catalogRollback.version, baseline);
  await request("secondary_reviewer", "followups", {
    incident_id: catalogRollback.pending_followups[0], notes: "Confirmed recovery to the catalog default.",
  });
  await request("security_reviewer", "exception-decisions", {...fallbackDecision, decision: "reject"});
  await deny("on_call", "transitions", transition("rollback", "staging", catalogRollback.generation, {
    version: exceptionalStage.version, ...incident("INC-128"),
  }));

  // Use a real deadline, with room for both approval requests under load.
  const shortExpiry = Math.floor(Date.now() / 1000) + 10;
  const expiring = await request("author", "exceptions", {...exception, expires_at: shortExpiry});
  const expiringApproval = await request("security_reviewer", "exception-decisions", {
    exception: expiring.id, decision: "approve",
  });
  assert.equal(expiringApproval.expires_at, shortExpiry);
  await sleep(Math.max(0, shortExpiry * 1000 - Date.now()) + 50);
  await deny("author", "optimize", {...prohibited, exception: expiringApproval.id});

  const exceptionAudit = await request("reviewer", "decisions");
  assert.equal(exceptionAudit.items.filter(row => row.operation === "exceptions").length, 3);
  assert.equal(exceptionAudit.items.filter(row => row.operation === "exception-decisions").length, 5);
  const serializedAudit = JSON.stringify(exceptionAudit.items);
  for (const privateValue of [exception.reason, exception.exposure, exception.controls]) {
    assert.equal(serializedAudit.includes(privateValue), false);
  }
  writeFileSync(decisionFile, JSON.stringify(exceptionAudit));
  run(".venv/bin/python", ...verifyArgs, "--previous", priorCheckpoint);

  {
    // Exercise a component-bound single prompt on its own scope. The analysis
    // binding in the ordinary research project above remains a routine edit.
    const componentRequest = (actor, path, body, status) => request(actor, path, body,
      status, randomUUID(), base.replace("research/", "unrelated/"));
    const componentFlow = await componentRequest("author", "");
    const style = componentFlow.lock.components["editorial-style"];
    const replacement = "Identify the strongest evidence and state its limitation.";
    const proposal = {component: "editorial-style", branch: "main", expected_generation: 1,
      expected_revision: style.revision, replacement, preview: true};
    const preview = await componentRequest("author", "component-revisions", proposal);
    const changed = await componentRequest("author", "component-revisions",
      {...proposal, preview: false, expected_preview: preview.preview_digest});
    const componentStudies = {};
    for (const [split, query] of Object.entries({
      development: "battery storage", selection: "grid storage", holdout: "heat pumps",
    })) {
      componentStudies[split] = (await componentRequest("author", "datasets", {
        name: "editorial-" + split, split,
        cases: [{id: split, group: split, input: {query}, checks: [{path: "/report", contains: query}]}],
      })).id;
    }
    const evaluateComponent = value => componentRequest("author", "optimize", {
      ...study({path: "/analysis/analyze/system_prompt", values: [value]}),
      baseline: componentFlow.default_version, dataset: componentStudies.development,
      selection: componentStudies.selection, holdout: componentStudies.holdout,
    });
    const tested = await evaluateComponent(replacement);
    assert.equal(tested.evidence.claim.candidate, changed.version.id);
    const shouldDeny = async (actor, path, body) => {
      assert.equal((await componentRequest(actor, path, body, 403)).code, "POLICY_DENIED");
    };
    const reviewInput = review(tested, "staging", 0, {plan: sharedPlan});
    await shouldDeny("reviewer", "reviews", reviewInput);
    const ownerInput = signoff(tested, "binding_owner", sharedPlan);
    await shouldDeny("binding_owner", "signoffs", ownerInput);
    const accepted = await componentRequest("unrelated_owner", "signoffs", ownerInput);
    assert.equal(accepted.change_class, "shared");
    assert.deepEqual(accepted.impact.registered_components, {"editorial-style": style.revision});
    const authorized = await componentRequest("reviewer", "reviews", reviewInput);
    assert.deepEqual(authorized.signoffs, [accepted.id]);
    await componentRequest("unrelated_owner", "signoffs", {...ownerInput, decision: "reject"});
    await shouldDeny("publisher", "transitions", transition("stage", "staging", 0, {review: authorized.id}));
    // An ordinary optimizer edit with no component proposal must need the same owner.
    const manual = await evaluateComponent("Only state supported evidence.");
    await shouldDeny("reviewer", "reviews", review(manual, "staging", 0));
    const manualApproval = await componentRequest("unrelated_owner", "signoffs",
      signoff(manual, "binding_owner", sharedPlan));
    assert.deepEqual(manualApproval.impact.registered_components, accepted.impact.registered_components);
    const staged = await componentRequest("runtime", "resolve", {environment: "staging"});
    assert.equal(staged.version, componentFlow.default_version);
    console.log("Shared component review passed · exact evaluated version, owner isolation, withdrawal and manual override");
  }

  await start({...teamConfig, governance: {enabled: false}}, false);
  await start();
  assert.equal((await request("runtime", "resolve", {environment: "production"})).version, baseline);
  const previousDigest = run("psql", "-XAt", "-v", "ON_ERROR_STOP=1", env.CONTEXTPLAY_DB_URL,
    "-c", "SELECT policy_sha256 FROM cp_governance_scopes WHERE project='studio'").trim();
  assert.match(previousDigest, /^[0-9a-f]{64}$/);
  const replacement = structuredClone(teamConfig);
  replacement.tenants[0].members.find(member => member.actor === "reviewer").roles = ["viewer", "payload"];
  replacement.governance.epoch = 2;
  const staleLease = await request("runtime", "resolve", {environment: "production"});

  // Pause a worker after it starts polling, submit work, rotate the binding,
  // and let the original worker attempt to claim the still-queued study.
  let pollerLog = "";
  run("psql", "-XAt", "-v", "ON_ERROR_STOP=1", env.CONTEXTPLAY_DB_URL,
    "-c", "CREATE ROLE governance_poller LOGIN SUPERUSER");
  const workerArgs = ["--config", config, "worker", "--team", team];
  poller = spawn(bin, workerArgs, {
    env: {...env, CONTEXTPLAY_DB_URL: env.CONTEXTPLAY_DB_URL.replace("user=contextplay", "user=governance_poller")},
    stdio: ["ignore", "ignore", "pipe"],
  });
  poller.stderr.on("data", chunk => { pollerLog += chunk; });
  const pollerExit = once(poller, "close");
  const pollerReady = () => run("psql", "-XAt", "-v", "ON_ERROR_STOP=1", env.CONTEXTPLAY_DB_URL,
    "-c", "SELECT count(*) > 0 FROM pg_stat_activity WHERE usename='governance_poller' AND state='idle'").trim() === "t";
  const readyUntil = Date.now() + 10000;
  while (!pollerReady() && poller.exitCode === null && Date.now() < readyUntil) await sleep(40);
  assert.ok(pollerReady(), "Original worker did not reach the queue poll: " + pollerLog);
  assert.ok(poller.kill("SIGSTOP"));
  // A stop inside a claim would keep the queue row locked. Resume and stop again until every session is idle.
  const pollerBusy = () => run("psql", "-XAt", "-v", "ON_ERROR_STOP=1", env.CONTEXTPLAY_DB_URL,
    "-c", "SELECT count(*) FROM pg_stat_activity WHERE usename='governance_poller' AND state<>'idle'").trim() !== "0";
  for (let tries = 0; pollerBusy(); tries++) {
    assert.ok(tries < 50, "Original worker never paused between claims: " + pollerLog);
    poller.kill("SIGCONT"); await sleep(5); poller.kill("SIGSTOP");
  }
  const pollingStudy = {operation: "optimize", request: study({
    path: "/analysis/analyze/system_prompt", values: ["Acknowledge assumptions in the polling fixture."],
  })};
  const fencedQueue = await request("author", "jobs", pollingStudy, 202);
  const readJob = id => request("author", "jobs/" + id, undefined, 200, randomUUID(), base.replace(flow, ""));
  const fencedJob = () => readJob(fencedQueue.id);
  assert.equal((await fencedJob()).attempt, 0);
  const staleEndpoint = base;
  priorServer = server;
  server = undefined;
  await start(replacement, false);
  replacement.governance.replaces = {sandbox: previousDigest};
  await start(replacement);
  assert.equal((await request("runtime", "resolve", {environment: "production"})).version, baseline);
  await deny("reviewer", "reviews", review(data, "staging", catalogRollback.generation), "FORBIDDEN");
  assert.equal((await request("runtime", "resolve", {environment: "staging"})).version, baseline);
  const expired = await request("runtime", "resolve", {
    environment: "production", pin_id: staleLease.pin_id,
  }, 422);
  assert.equal(expired.code, "STALE_PIN");
  assert.ok(poller.kill("SIGCONT"));
  const workerDeadline = AbortSignal.timeout(10000);
  const [oldWorkerExit] = await Promise.race([pollerExit, once(workerDeadline, "abort").then(() => {
    assert.fail("Original worker did not stop after the policy rotation");
  })]);
  assert.ok(oldWorkerExit > 0);
  assert.match(pollerLog, /governance binding changed/i);
  assert.equal((await fencedJob()).state, "queued");
  assert.equal((await fencedJob()).attempt, 0);
  run(bin, ...workerArgs, "--once");
  const outdated = await fencedJob();
  assert.equal(outdated.state, "failed", JSON.stringify(outdated.result));
  assert.equal(outdated.result.code, "INVALID_JOB");
  assert.equal(outdated.attempt, 1);
  assert.equal(outdated.study_pages ?? 0, 0);
  const fresh = await request("author", "jobs", pollingStudy, 202);
  run(bin, ...workerArgs, "--once");
  const completed = await readJob(fresh.id);
  assert.equal(completed.state, "complete", JSON.stringify(completed.result));
  assert.equal(completed.attempt, 1);
  const blocked = await request("on_call", "transitions", rollback, 500, rollbackReceipt, staleEndpoint);
  assert.equal(blocked.code, "STORAGE_ERROR");

  console.log("Governed releases passed · independent reviews, monitored canary, incident follow-up, bounded exceptions and restart");
} finally {
  if (poller && poller.exitCode === null && poller.signalCode === null) {
    const exited = once(poller, "exit");
    poller.kill("SIGKILL");
    await exited;
  }
  await stop();
  await stop(priorServer);
  if (dbStarted) run("pg_ctl", "-D", cluster, "-m", "fast", "-w", "stop");
  rmSync(root, {recursive: true, force: true});
}
