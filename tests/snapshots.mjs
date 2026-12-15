import {strict as assert} from "node:assert";
import {execFileSync} from "node:child_process";
import {createCipheriv, createHash, randomBytes} from "node:crypto";
import {chmod, mkdir, mkdtemp, readFile, readdir, rm, stat, symlink, truncate, writeFile} from "node:fs/promises";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {test} from "node:test";
import {readSnapshot, writeSnapshot} from "../sdk/typescript/dist/snapshot.js";

const key = randomBytes(32).toString("base64");
const badKey = randomBytes(32).toString("base64");
const digest = bytes => createHash("sha256").update(bytes).digest("hex");
const value = {
  release: "synthetic-release-evidence",
  "": {observed: [true, null, -12.345, 1e-7, 1e21]},
  "𐀀": {text: "éclair 🌐", escaped: "line\nnext"},
};

function python(operation, path, fields = {}) {
  const script = `
import asyncio, json, sys
from contextplay.snapshot import read_snapshot, write_snapshot
request = json.load(sys.stdin)
fn = read_snapshot if request["operation"] == "read" else write_snapshot
sys.stdout.write(json.dumps(asyncio.run(fn(request["path"], request["key"], request["argument"]))))
`;
  return JSON.parse(execFileSync(".venv/bin/python", ["-c", script], {
    input: JSON.stringify({operation, path, key, ...fields}), encoding: "utf8",
    stdio: ["pipe", "pipe", "pipe"],
  }));
}

const pythonRead = (path, expected, options = {}) => python("read", path, {argument: expected, ...options});
const pythonWrite = (path, content, options = {}) => python("write", path, {argument: content, ...options});
const rejectPython = (operation, pattern) => assert.throws(operation, error => pattern.test(error.stderr));

async function workspace(fn) {
  const root = await mkdtemp(join(tmpdir(),"contextplay-snapshots-"));
  try {
    await fn(join(root, "private"), root);
  } finally {
    await rm(root, {force: true, recursive: true});
  }
}

test("Python and TypeScript share canonical files and digest fencing", () => workspace(async directory => {
  const path = join(directory, "release");
  const first = pythonWrite(path, value);
  const encrypted = await readFile(path);
  assert.equal(first, digest(encrypted));
  assert.equal(encrypted.subarray(0, 7).toString("hex"), "4350534e415001");
  assert.doesNotMatch(encrypted.toString("latin1"), /synthetic-release-evidence/);
  assert.deepEqual(await readSnapshot(path, key, first), value);
  assert.equal((await stat(directory)).mode & 0o7777, 0o700);
  assert.equal((await stat(path)).mode & 0o7777, 0o600);

  const second = await writeSnapshot(path, key, value);
  assert.notEqual(first, second);
  assert.deepEqual(pythonRead(path, second), value);
  await assert.rejects(readSnapshot(path, key, first), /digest mismatch/i);
  await writeFile(path, encrypted);
  rejectPython(() => pythonRead(path, second), /digest mismatch/i);
  await assert.rejects(readSnapshot(path, key, second), /digest mismatch/i);
}));

test("reads reject malformed digests, bad keys, tags, permissions, and payloads", () => workspace(async (directory, root) => {
  const path = join(directory, "release");
  const expected = await writeSnapshot(path, key, value);
  const bytes = await readFile(path);
  for (const invalid of [key.trimEnd() + "\n", key.slice(0, -1), key.replace(/.$/, "_")]) {
    await assert.rejects(writeSnapshot(path, invalid, value), /canonical.*base64/i);
    rejectPython(() => pythonWrite(path, value, {key: invalid}), /canonical.*base64/i);
  }
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  const alias = key.slice(0, -2) + alphabet[alphabet.indexOf(key.at(-2)) + 1] + "=";
  await assert.rejects(readSnapshot(path, alias, expected), /canonical.*base64/i);
  rejectPython(() => pythonRead(path, expected, {key: alias}), /canonical.*base64/i);
  await assert.rejects(readSnapshot(path, key, expected.toUpperCase()), /lowercase/);
  rejectPython(() => pythonRead(path, expected.toUpperCase()), /lowercase/);
  await assert.rejects(readSnapshot(path, badKey, expected), /authentication failed/i);
  rejectPython(() => pythonRead(path, expected, {key: badKey}), /authentication failed/i);

  await chmod(path, 0o644);
  await assert.rejects(readSnapshot(path, key, expected), /0600/);
  rejectPython(() => pythonRead(path, expected), /0600/);
  await chmod(path, 0o600);
  const linked = join(directory, "symlink");
  await symlink(path, linked);
  await assert.rejects(readSnapshot(linked, key, expected), /ELOOP/);
  rejectPython(() => pythonRead(linked, expected), /too many levels of symbolic links/i);
  await chmod(directory, 0o755);
  await assert.rejects(readSnapshot(path, key, expected), /0700/);
  rejectPython(() => pythonRead(path, expected), /0700/);
  await chmod(directory, 0o700);
  const linkedDirectory = join(root, "symlink");
  await symlink(directory, linkedDirectory);
  await assert.rejects(readSnapshot(join(linkedDirectory, "release"), key, expected));
  rejectPython(() => pythonRead(join(linkedDirectory, "release"), expected), /not a directory|symbolic links/i);

  const tampered = Buffer.from(bytes);
  tampered[tampered.length - 1] ^= 0x01;
  await writeFile(path, tampered);
  await assert.rejects(readSnapshot(path, key, digest(tampered)), /authentication failed/i);
  rejectPython(() => pythonRead(path, digest(tampered)), /authentication failed/i);

  const nonce = randomBytes(12);
  const cipher = createCipheriv("aes-256-gcm", Buffer.from(key, "base64"), nonce);
  cipher.setAAD(Buffer.from("contextplay.release-snapshot.v1"));
  const noncanonical = Buffer.concat([bytes.subarray(0, 7), nonce, cipher.update('{"b":1,"a":2}'),
    cipher.final(), cipher.getAuthTag()]);
  await writeFile(path, noncanonical);
  await assert.rejects(readSnapshot(path, key, digest(noncanonical)), /canonical snapshot payload/i);
  rejectPython(() => pythonRead(path, digest(noncanonical)), /canonical snapshot payload/i);

  await truncate(path, 5 * 1024 * 1024);
  await assert.rejects(readSnapshot(path, key, expected), /size/i);
  rejectPython(() => pythonRead(path, expected), /size/i);
  await assert.rejects(writeSnapshot(path, key, {large: "x".repeat(4 * 1024 * 1024)}), /4 MiB/);
}));

test("concurrent replacement leaves a single whole file and failed writes clean their temporary files", () => workspace(async directory => {
  const path = join(directory, "release");
  const versions = Array.from({length: 8}, (_, index) => ({index, text: "x".repeat(50_000)}));
  const digests = await Promise.all(versions.map(version => writeSnapshot(path, key, version)));
  const latest = digest(await readFile(path));
  assert.deepEqual(await readSnapshot(path, key, latest), versions[digests.indexOf(latest)]);
  assert.deepEqual(await readdir(directory), ["release"]);
  const collision = join(directory,"existing-directory");
  await mkdir(collision, {mode: 0o700});
  await assert.rejects(writeSnapshot(collision, key, value));
  rejectPython(() => pythonWrite(collision, value), /is a directory/i);
  assert.deepEqual((await readdir(directory)).sort(), ["existing-directory", "release"]);
}));
