// Run trusted examples on a disposable service. No production or demo state is used.
import assert from "node:assert/strict";
import {spawn, execFile} from "node:child_process";
import {once} from "node:events";
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from "node:fs";
import {join, resolve} from "node:path";
import {tmpdir} from "node:os";
import {promisify} from "node:util";
import {createServer} from "node:net";
import {waitForService} from "./remote/ready.mjs";

const run = promisify(execFile);
const folder = mkdtempSync(join(tmpdir(), "cp-script-test-"));
const root = resolve(".");
const python = resolve(process.argv[2] ?? ".venv/bin/python");
const crew = process.argv[3] && resolve(process.argv[3]);
const tracks = crew ? ["python", "langgraph", "langchain", "deepagents", "adk", "crewai"] : ["python", "langgraph"];
const env = {PATH:process.env.PATH, HOME:folder, TMPDIR:folder, LC_ALL:"C"};
const config = join(folder,"config.yaml");
const launcher = join(root,"scripts/observe.py");
const ship = ["--config", join(root,"examples/python/standalone/observe.yaml")];
const options = {cwd:folder, env, timeout:60000};
const text = path => readFileSync(path, "utf8");
const json = path => JSON.parse(text(path));
const read = async path => {
  const response = await fetch(path, {signal:AbortSignal.timeout(5000)});
  assert.equal(response.status,200);
  return response.json();
};
let server;
async function stop() {
  if (server && server.exitCode === null && server.signalCode === null) {
    const done = once(server,"exit");
    server.kill();
    await done;
  }
}
async function start() {
  server = spawn(resolve("target/debug/contextplay"),
    ["--config",config,"serve","--listen","127.0.0.1:0"], {env,cwd:folder,stdio:["ignore","ignore","pipe"]});
  return (await waitForService(server)) + "/v1/projects/studio";
}

try {
  writeFileSync(config, text("config.yaml")
    .replace("research: workflows/research.yaml","research: "+resolve("workflows/research.yaml"))
    .replace("executable: .venv", "executable: "+resolve(".venv"))
    .replace("pythonpath: sdk/python","pythonpath: "+resolve("sdk/python")));
  const api = await start();
  const route = "/platform/workflows/research";
  const original = await read(api+"/workspace");
  const jobs = [];
  for (const track of tracks) {
    const file = join(folder,track+".py");
    const out = join(folder,track+".json");
    writeFileSync(file,text("examples/"+track+"/standalone/team.py"));
    const result = await run(track === "crewai" ? crew : python,
      ["-I",launcher,"--out",out,"--collector",api+route+"/observations",
       ...(track === "python" ? ship : []),track,file],options);
    assert.doesNotMatch(result.stderr,/collector unavailable/);
    const report = json(out);
    assert.equal(report.entries.tool,1);
    assert.equal(report.entries.model,track === "python" ? 1 : 3);
    assert.equal(report.dropped,0);
    jobs.push(report);
  }
  await stop();
  const restarted = await start();
  const after = await read(restarted+"/workspace");
  assert.deepEqual(original.channel,after.channel);
  assert.deepEqual(original.audit,after.audit);
  for (const report of jobs) {
    const graph = await read(restarted+route+"/graphs/"+report.run_id);
    assert.equal(graph.replay_eligible,false);
    assert.equal(graph.fidelity,"metadata");
    assert.deepEqual(graph.edges,[]);
    assert.deepEqual(graph.nodes.flatMap(n=>n.events).sort(),report.events.map(e=>e.id).sort());
    for (const event of report.events) {
      const stored = await read(restarted+route+"/observations/"+event.id);
      for (const [key,value] of Object.entries(event)) assert.deepEqual(stored[key], value);
      assert.equal(event.status,"attempted");
      assert.equal(event.attempt,0);
      assert.doesNotMatch(JSON.stringify(stored),/Cedar Parts|GX-42|North Pier|Dock 7|P-104/);
    }
    console.log(report.framework, "persisted",report.events.length,"metadata events without replay");
  }

  const app = join(folder,"work.py");
  const out = join(folder,"limited.json");
  const calls = join(folder,"calls");
  writeFileSync(app, `import sys
from pathlib import Path
assert sys.argv[1:]==["--mode","private-input"]
def model(secret):
    return secret
for i in range(133): model(sys.argv[-1])
Path("calls").open("a").write("1")
sys.exit(9)
`);
  const invoke = (...params)=>run(python,["-I",launcher,...params,"python",app,"--mode","private-input"],options);
  const bad = createServer(socket=>socket.once("data",()=>socket.end("bad response\r\n")));
  bad.listen(0,"127.0.0.1");
  await once(bad,"listening");
  try {
    const local = "http://127.0.0.1:"+bad.address().port+"/observations";
    await assert.rejects(invoke(...ship,"--out",out,"--collector",local),
      e=> e.code===9 && e.stderr.includes("collector unavailable"));
  } finally { bad.close(); }
  assert.equal(json(out).dropped,5);
  assert.equal(json(out).script_status,"error");
  assert.equal(json(out).events.length,128);
  assert.equal(text(out).includes("private-input"),false);
  await assert.rejects(invoke("--out",out),e=>e.code===2);
  await assert.rejects(invoke("--collector","http://127.0.0.1:bad/observations"),e=>e.code===2);
  await assert.rejects(invoke("--collector","https://example.invalid/observations"),e=>e.code===2);
  assert.equal(text(calls),"1");
  console.log("Observation launcher passed · metadata, restart, unchanged release, limit, collector fault, no retry");
} finally {
  await stop();
  rmSync(folder,{recursive:true,force:true});
}
