// Exercise component locks with fresh Rust CLI processes against one private SQLite registry.
import assert from "node:assert/strict";
import {execFile, spawn, spawnSync} from "node:child_process";
import {randomUUID} from "node:crypto";
import {once} from "node:events";
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join, resolve} from "node:path";

const cwd = mkdtempSync(join(tmpdir(), "cp-components-"));
const config = join(cwd, "config.yaml");
const bin = resolve(process.argv[2] || "target/debug/contextplay");
const options = {cwd, env: {HOME: cwd, PATH: process.env.PATH}, encoding: "utf8", timeout: 45000};
const command = (args, key = randomUUID()) => ["--config", config, "--key", key, "platform", ...args];
function invoke(args, body, status = 0, key) {
  return invokeText(args, JSON.stringify(body), status, key);
}
function invokeText(args, input, status = 0, key) {
  const result = spawnSync(bin, command(args, key), {...options, input});
  assert.equal(result.status, status, args.join(" ") + " " + (result.stderr || result.stdout).slice(0, 400));
  return JSON.parse(result.stdout || result.stderr);
}

function compete(args, replacement) {
  return new Promise((resolve, reject) => {
    const child = execFile(bin, command(args), options, (error, stdout, stderr) => {
      try {
        if (error && error.code !== 1) throw error;
        resolve(JSON.parse(stdout || stderr));
      } catch (failure) {
        reject(failure);
      }
    });
    child.stdin.end(JSON.stringify(replacement));
  });
}

const component = "headline-style";
const initial = "Write a short title.";
const next = "Keep one idea per line.";
const entry = {topic: "Keyboard shortcuts"};
const include = name => ({$include: name});
function workflow(id, alias, mapped = true) {
  return {
    id, format: 1, output_agent: "layout",
    entry_schema: {type: "object", properties: {topic: {type: "string"}}, required: ["topic"]},
    models: {classic: {provider: "offline", name: "synthetic:1"}},
    fragments: {[alias]: initial, wrapper: include(alias), window: {max_tokens: 16000}},
    ...(mapped ? {component_ids: {[alias]: component, wrapper: "parent-style", window: "title-window"}} : {}),
    agents: [
      {id: "writer", calls: [{id: "title", context: {
        system_prompt: include("wrapper"), user_prompt: "{{ entry.topic }}", model: {id: "classic"},
        context_window: include("window"),
      }, offline_output: "{{ context.system_prompt }}"}]},
      {id: "layout", depends_on: ["writer"], calls: [{id: "format", context: {
        user_prompt: "{{ upstream.writer }}", model: {id: "classic"},
      }, offline_output: "{{ context.user_prompt }}"}]},
    ],
  };
}
const show = (...path) => invoke(["show", ...path]);
const versionState = version => show("slides", "component-states", version);
const source = (version, selected = component, workflow = "slides", status = 0) =>
  invoke(["component-source", workflow, version, selected], undefined, status);
const proposal = (branch, generation, revision, apply) => [
  "component-revision", "slides", component, "-", "--branch", branch,
  "--generation", String(generation), "--revision", revision, ...(apply ? ["--apply", apply] : []),
];
async function wireChecks(base, revision, structuredVersion) {
  const server = spawn(bin, ["--config", config, "serve", "--listen", "127.0.0.1:0"],
    {...options, stdio: ["ignore", "ignore", "pipe"]});
  try {
    const origin = await new Promise((resolve, reject) => {
      const timeout = setTimeout(() => reject(new Error("Local HTTP startup timed out")), 10_000).unref();
      server.once("error", reject);
      server.once("exit", code => reject(new Error(`Local HTTP server exited with code ${code}`)));
      let notes = "";
      server.stderr.setEncoding("utf8").on("data", text => {
        notes += text;
        const address = notes.match(/ContextPlay at (http:\/\/127\.0\.0\.1:\d+)\n/);
        if (address) {
          clearTimeout(timeout);
          resolve(address[1]);
        }
      });
    });
    const api = `${origin}/v1/projects/studio`;
    const work = "/platform/workflows";
    const revise = `${work}/slides/component-revisions`;
    const submit = (path, body, contentType = "application/json") =>
      fetch(api + path, {method: "POST", body, headers: {
        "Content-Type": contentType, "Idempotency-Key": randomUUID(),
      }, signal: AbortSignal.timeout(10_000)});
    const get = path => fetch(api + path, {signal: AbortSignal.timeout(10_000)});
    const rawRegistration = JSON.stringify({id: "wire", manifest: workflow("wire", "voice")});
    const rawRevision = `{"component":"${component}","expected_revision":"${revision}","branch":"main","expected_generation":1,"preview":true,`;
    for (const [path, raw] of [
      [work, rawRegistration.replace('"id":"wire"', '"id":"discarded","id":"wire"')],
      [work, rawRegistration.replace('"format":1', '"format":2,"format":1')],
      [work, rawRegistration.replace('"max_tokens":16000', '"max_tokens":9007199254740993')],
      [revise, rawRevision.replace('"expected_generation":1', '"expected_generation":9007199254740993') + '"replacement":"Updated"}'],
      [revise, rawRevision + '"replacement":null,"replacement":"Updated"}'],
      [revise, rawRevision + '"replacement":{"key":1,"key":2}}'],
      [revise, rawRevision + '"replacement":{"key":9007199254740993}}'],
      [revise, rawRevision + '"replacement_json":"{\\"key\\":1,\\"key\\":2}"}'],
    ]) {
      const response = await submit(path, raw);
      assert.equal(response.status, 422, await response.clone().text());
      const refusal = await response.json();
      assert.equal(refusal.code, "INVALID_INPUT");
      // A plain {"key":1} is also INVALID_INPUT here, so the wire rule must be the stated reason.
      assert.match(refusal.message, /unique object keys and integers between/, raw);
    }
    assert.equal((await get(`${work}/wire`)).status, 404);
    const head = await get(`${work}/slides/branches/main`);
    assert.equal((await head.json()).version, base);
    assert.equal((await submit(work, rawRegistration, "text/plain")).status, 415);
    assert.equal((await submit(work, rawRegistration + " ".repeat(1_048_576))).status, 413);
    const valid = await submit(work, rawRegistration, "application/vnd.contextplay+json");
    assert.equal(valid.status, 200);
    const validPreview = await submit(revise, rawRevision + '"replacement":"Updated"}');
    assert.equal(validPreview.status, 200);
    assert.equal(JSON.parse((await validPreview.json()).changes_json)[0].after, "Updated");
    const pinned = await get(`${work}/slides/component-sources/${structuredVersion}/title-window`);
    assert.equal(pinned.status, 200);
    assert.match(pinned.headers.get("cache-control"), /\bno-store\b/);
    assert.deepEqual(JSON.parse((await pinned.json()).source_json), {max_tokens: 17000});
    const ordinary = await submit("/drafts", '{"instruction":"unapproved","instruction":"Write a short title."}');
    assert.equal(ordinary.status, 200);
  } finally {
    if (server.exitCode === null && server.signalCode === null) {
      const exited = once(server, "exit");
      server.kill("SIGTERM");
      await exited;
    }
  }
}
try {
  writeFileSync(config, readFileSync("config.yaml", "utf8")
    .replace("  workflows:\n    research: workflows/research.yaml", "  workflows: {}")
    .replace("seed_demo_invocation: true", "seed_demo_invocation: false")
    .replace("executable: .venv", "executable: " + resolve(".venv"))
    .replace("pythonpath: sdk/python", "pythonpath: " + resolve("sdk/python")));
  const slides = invoke(["import", "-"], workflow("slides", "voice"));
  const other = invoke(["import", "-"], workflow("news", "headline"));
  const old = invoke(["import", "-"], workflow("legacy", "voice", false));
  assert.equal(old.lock.format, 1);
  assert.equal(slides.lock.format, 2);
  const impact = () => invoke(["component-impact", component]);
  const first = impact();
  assert.deepEqual(first.items.map(x => x.id), ["news", "slides"]);
  const revision = slides.lock.components[component].revision;
  for (const item of first.items) {
    assert.equal(item.revision, revision);
    assert.deepEqual(item.bindings, {"writer/title": ["system_prompt"]});
    assert.deepEqual(item.direct_bindings, {});
    assert.deepEqual(item.reverse_dependencies[item.fragment], ["wrapper"]);
    assert.deepEqual(item.downstream_agents, ["layout", "writer"]);
  }
  assert(!JSON.stringify(first).includes(initial));
  assert.deepEqual(invoke(["component-impact", "missing"]).items, []);
  const base = slides.default_version;
  assert.deepEqual(source(base), {
    version: base, component, fragment: "voice", basis: "registration",
    revision, source_json: JSON.stringify(initial),
  });
  assert.deepEqual(JSON.parse(source(base, "parent-style").source_json), include("voice"));
  assert.equal(source(base, "missing-component", "slides", 1).code, "NOT_FOUND");
  assert.equal(source(other.default_version, component, "slides", 1).code, "NOT_FOUND");
  assert.equal(source(base, component, "missing-workflow", 1).code, "NOT_FOUND");
  const originalConfig = readFileSync(config, "utf8");
  writeFileSync(config, originalConfig.replace("  workflows: {}", "  workflows:\n    unrelated: missing.yaml"));
  assert.equal(source(base).source_json, JSON.stringify(initial));
  writeFileSync(config, originalConfig);
  for (const name of ["docs", "manual", "race"]) invoke(["branch", "slides", name, base]);
  const prior = invoke(["version", "slides", "-", "--branch", "docs", "--generation", "1"],
    {writer: {title: {user_prompt: "Topic {{ entry.topic }}"}}});
  const branch = () => show("slides", "branches", "docs");
  const request = digest => proposal("docs", 2, revision, digest);
  const preview = invoke(request(), next);
  assert.equal(preview.generation, 2);
  assert.deepEqual(preview.changes, [{path: "/writer/title/system_prompt", op: "replace", before: initial, after: next}]);
  assert.deepEqual(JSON.parse(preview.changes_json), preview.changes);
  assert.equal(branch().version, prior.id);
  assert.equal(invoke(request(), include("wrapper"), 1).code, "INVALID_INPUT");
  assert.equal(invoke(request(preview.preview_digest), next + " Changed.", 1).code, "STALE_PLAN");
  const key = randomUUID();
  const saved = invoke(request(preview.preview_digest), next, 0, key);
  assert.deepEqual(invoke(request(preview.preview_digest), next, 0, key), saved);
  assert.equal(invoke(request(preview.preview_digest), next, 1).code, "STALE_GENERATION");
  assert.equal(saved.version.parent_version, prior.id);
  assert.equal(saved.generation, 3);
  assert(!Object.hasOwn(saved, "changes_json"));
  assert.equal(branch().version, saved.version.id);
  assert.equal(saved.version.context.writer.title.user_prompt, "Topic {{ entry.topic }}");
  const current = versionState(saved.version.id);
  assert.equal(current.basis, "component_revision");
  assert.deepEqual(current.overrides, {});
  assert.equal(current.components[component].revision, preview.revision);
  assert.notEqual(current.components["parent-style"].revision, slides.lock.components["parent-style"].revision);
  assert.deepEqual(source(saved.version.id), {
    version: saved.version.id, component, fragment: "voice", basis: "component_revision",
    revision: preview.revision, source_json: JSON.stringify(next),
  });
  assert.equal(source(base).source_json, JSON.stringify(initial));
  assert(!Object.hasOwn(current.components[component], "source_json"));
  assert.equal(invoke(proposal("docs", 3, revision), initial, 1).code, "STALE_GENERATION");
  const undo = invoke(proposal("docs", 3, preview.revision), initial);
  const reverted = invoke(proposal("docs", 3, preview.revision, undo.preview_digest), initial);
  assert.deepEqual(reverted.version.context, prior.context);
  assert.deepEqual(versionState(saved.version.id), current);
  assert.equal(versionState(reverted.version.id).components[component].revision, revision);
  assert.equal(source(reverted.version.id).source_json, JSON.stringify(initial));

  const window = "title-window";
  const windowRevision = slides.lock.components[window].revision;
  invoke(["branch", "slides", "structured", base]);
  const windowArgs = ["component-revision", "slides", window, "-", "--branch", "structured",
    "--generation", "1", "--revision", windowRevision];
  const textArgs = [...windowArgs, "--replacement-json"];
  for (const invalid of ['{"max_tokens":17000,"max_tokens":18000}',
    '{"max_tokens":9007199254740993}', '{max_tokens:17000}']) {
    assert.equal(invokeText(textArgs, invalid, 1).code, "INVALID_INPUT");
    assert.equal(show("slides", "branches", "structured").version, base);
  }
  const structured = {max_tokens: 17000};
  const structuredKey = randomUUID();
  const structuredPreview = invoke(windowArgs, structured, 0, structuredKey);
  assert.deepEqual(invokeText(textArgs, '{ "max_tokens" : 17000 }', 0, structuredKey), structuredPreview);
  assert.deepEqual(JSON.parse(structuredPreview.changes_json), structuredPreview.changes);
  const structuredSaved = invokeText([...textArgs, "--apply", structuredPreview.preview_digest], '{"max_tokens":17000}');
  assert.deepEqual(JSON.parse(source(structuredSaved.version.id, window).source_json), structured);
  assert.deepEqual(JSON.parse(source(base, window).source_json), {max_tokens: 16000});
  const shadow = invoke(["version", "slides", "-", "--branch", "manual", "--generation", "1"],
    {writer: {title: {system_prompt: initial}}});
  assert.equal(invoke(proposal("manual", 2, revision), next, 1).code, "CONFLICT");
  assert.equal(show("slides", "branches", "manual").version, shadow.id);
  assert.deepEqual(versionState(shadow.id).overrides, {"writer/title": ["system_prompt"]});
  const attempts = ["One line.", "One sentence."].map(value => {
    const preview = invoke(proposal("race", 1, revision), value);
    return {value, args: proposal("race", 1, revision, preview.preview_digest)};
  });
  const race = await Promise.all(attempts.map(({value,args}) => compete(args, value)));
  assert.equal(race.filter(result => result.code === "STALE_GENERATION").length, 1);
  assert.equal(race.filter(result => result.generation === 2).length, 1);
  const run = scope => {
    const plan = invoke(["plan", "slides", saved.version.id, "--scope", scope, "--input", "-",
      ...(scope === "prompt" ? ["--target", "writer", "--call", "title"] : [])], entry);
    const report = invoke(["run", "slides", plan.id, "--expected-plan-digest", plan.plan_digest]);
    assert.equal(report.actual_calls, scope === "prompt" ? 1 : 2);
    return report.candidate.calls[0].request;
  };
  const single = run("prompt");
  assert.equal(single.messages[0].content, next);
  assert.deepEqual(run("workflow"), single);
  assert.deepEqual(first, impact());
  assert.equal(show("news", "branches", "main").version, other.default_version);
  assert.equal(show("slides", "branches", "main").version, base);
  for (const name of ["slides", "news"]) {
    assert.deepEqual(show(name, "environments").items, []);
    assert.deepEqual(show(name, "audit").items, []);
  }
  await wireChecks(base, revision, structuredSaved.version.id);
  console.log("Component CLI passed · nested consumers, reviewed branch edits, override conflicts, concurrent saves and isolated execution");
} finally {
  rmSync(cwd, {recursive: true, force: true});
}
