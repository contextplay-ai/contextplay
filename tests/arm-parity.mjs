// Emit exact arm reports from the ordinary installed Node SDK.
import {deepStrictEqual, equal, throws} from "node:assert/strict";
import {readFileSync} from "node:fs";
import {Experiment, digest, render} from "@contextplay/sdk";

const packageDir = new URL("./node_modules/@contextplay/sdk/", import.meta.url);
equal(import.meta.resolve("@contextplay/sdk").startsWith(packageDir.href), true);
const fixture = JSON.parse(readFileSync(new URL("./slides.json", import.meta.url), "utf8"));
const snapshot = fixture.invocation;
const entry = {brief: snapshot.inputs.topic + ": tutorial", audience: snapshot.inputs.audience};
const edit = {step: "title", field: "instruction", value: fixture.candidate.title.instruction};

function infer(step, request) {
  const text = request.messages.at(-1).content;
  const instruction = request.messages[0].content;
  if (step === "outline") return text.split(":", 1)[0];
  const suffix = " for " + request.messages[1].content.slice("Audience: ".length);
  if (instruction === edit.value) return text + suffix;
  equal(instruction, fixture.release.title.instruction);
  return "A practical introduction to " + text.toLowerCase() + suffix;
}

function workflow(input, invoke) {
  const topic = invoke("outline", {brief: input.brief});
  if (input.skip_title) return {topic};
  const title = invoke("title", {topic, audience: input.audience});
  return {title, layout: title.length <= 40 ? "single line" : "wrap"};
}

equal(digest(fixture.release), snapshot.release);
equal(digest(fixture.candidate), fixture.candidate_revision);
equal(digest(fixture.edge), fixture.edge_digest);
const suites = [];
for (const prompt_first of [true, false]) {
  for (const saved of [false, true]) {
    for (const compare of [false, true]) {
      const experiment = new Experiment(fixture.release, render, infer, workflow);
      const chosen = saved ? snapshot : {step: "title", inputs: snapshot.inputs};
      const promptRun = () => experiment.run("prompt", edit, {snapshot: chosen, compare});
      const workflowRun = () => experiment.run("workflow", edit, {entry, compare});
      let prompt, full;
      if (prompt_first) {
        prompt = promptRun();
        full = workflowRun();
      } else {
        full = workflowRun();
        prompt = promptRun();
      }
      const skipped = experiment.run("workflow", edit, {entry: {...entry, skip_title: true}, compare});
      deepStrictEqual(experiment.release, fixture.release);
      suites.push({prompt_first, saved, compare, prompt, workflow: full, skipped});
    }
  }
}

const failures = [];
for (const mode of ["success", "propagated", "caught"]) {
  const timeout = new Error("synthetic title timeout");
  const dispatched = [];
  const retained = [];
  const experiment = new Experiment(fixture.release, render, (step, request) => {
    dispatched.push(step);
    if (step === "title" && mode !== "success") throw timeout;
    return infer(step, request);
  }, (inputs, invoke) => {
    retained.push(invoke);
    try {
      return workflow(inputs, invoke);
    } catch (error) {
      if (mode !== "caught" || error !== timeout) throw error;
      return {discarded: true};
    }
  });
  const run = () => experiment.run("workflow", edit, {entry, compare: mode !== "success"});
  const result = mode === "success" ? run().candidate : undefined;
  if (result) equal(result.calls.length, 2);
  else throws(run, (error) => error === timeout);
  deepStrictEqual(dispatched, ["outline", "title"]);
  equal(retained.length, 1);
  throws(() => retained[0]("title", snapshot.inputs), /arm is closed/);
  deepStrictEqual(dispatched, ["outline", "title"]);
  if (result) equal(result.calls.length, 2);
  failures.push({mode, dispatched, closed: true});
}

const recipe = {instruction: "old"};
const shared = {outline: recipe, title: recipe};
const experiment = new Experiment(shared, (_, fields) => fields.instruction, (_, value) => value,
  (input, invoke) => [invoke("outline", input), invoke("title", input)]);
const shared_recipe = experiment.run("workflow", {...edit, value: "new"}, {entry: "topic", compare: true});
deepStrictEqual(shared_recipe.baseline.result, ["old", "old"]);
deepStrictEqual(shared_recipe.candidate.result, ["old", "new"]);
equal(shared_recipe.baseline.revision, digest({outline: {instruction: "old"}, title: {instruction: "old"}}));
equal(shared_recipe.candidate.revision, digest({outline: {instruction: "old"}, title: {instruction: "new"}}));
deepStrictEqual(experiment.release, {outline: {instruction: "old"}, title: {instruction: "old"}});
deepStrictEqual(shared, experiment.release);

const evidence = {suites, failures, shared_recipe};
process.stdout.write(JSON.stringify({evidence, sha256: digest(evidence)}) + "\n");
