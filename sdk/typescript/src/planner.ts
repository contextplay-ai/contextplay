import { spawnSync } from "node:child_process";
import { isAbsolute } from "node:path";

const format = "contextplay-plan-v1";
/** @internal Shared planner and renderer document limit. */
export const maxDocumentBytes = 262_144;
const maxInferences = 0xffff_ffff;
const errorCodes = new Set([
  "NOT_FOUND", "AMBIGUOUS", "STALE", "WRONG_TARGET", "MISSING_INPUT",
  "EFFECT_RISK", "WRONG_BUILD", "BUDGET_EXCEEDED", "INVALID_INPUT",
]);

/** Issue raised when the trusted local executable fails to decide. */
export class PlannerUnavailable extends Error {}

export type Patch = { binding: string; slot: string; expected: string; value: string };
export type Action =
  | { kind: "infer_one"; patch: Patch | null }
  | { kind: "run_root"; build: string; patch: Patch | null };
export type Decision =
  | { format: typeof format; ok: true; actions: Action[]; inferences: number }
  | { format: typeof format; ok: false; code: string };

/**
 * Request one decision from an operator-selected, absolute executable path.
 * Pass a Uint8Array to preserve the original serialized document.
 * Use on a control path or worker thread since process startup is synchronous.
 */
export function planDecisionSync(document: unknown, executable: string, timeoutMs = 5_000): Decision {
  if (!isAbsolute(executable)) throw new TypeError("the planner executable needs an absolute path");
  const payload = encodeDecisionDocument(document);
  if (payload === undefined) return invalidDecision();

  const result = spawnSync(executable, [], {
    input: payload,
    env: {},
    stdio: ["pipe", "pipe", "ignore"],
    timeout: timeoutMs,
    maxBuffer: maxDocumentBytes + 1024,
  });
  if (result.error || result.status !== 0) {
    throw new PlannerUnavailable("local replay planner could not provide a decision");
  }
  let output: string;
  try {
    // Reject invalid UTF-8 like the sidecar transport and Python instead of substituting U+FFFD.
    output = new TextDecoder("utf-8", {fatal: true, ignoreBOM: true}).decode(result.stdout);
  } catch {
    throw new PlannerUnavailable("local replay planner returned an incompatible decision");
  }
  return decodeDecision(output);
}

/** @internal Construct the existing local invalid-document decision. */
export function invalidDecision(): Decision {
  return { format, ok: false, code: "INVALID_INPUT" };
}

/** @internal Encode an input for either local planner transport. */
export function encodeDecisionDocument(document: unknown): Uint8Array | undefined {
  try {
    const serialized = document instanceof Uint8Array ? document : JSON.stringify(document);
    if (serialized === undefined) return undefined;
    const payload = typeof serialized === "string" ? Buffer.from(serialized, "utf8") : serialized;
    return payload.byteLength <= maxDocumentBytes ? payload : undefined;
  } catch {
    return undefined;
  }
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function hasKeys(value: Record<string, unknown>, keys: string[]): boolean {
  return Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
}

function nonempty(value: unknown): value is string {
  return typeof value === "string" && value.trim().length > 0;
}

function validAction(value: unknown, baseline: boolean): value is Action {
  if (!record(value)) return false;
  if (value.kind === "infer_one") {
    if (!hasKeys(value, ["kind", "patch"])) return false;
  } else if (value.kind === "run_root") {
    if (!hasKeys(value, ["kind", "patch", "build"]) || !nonempty(value.build)) return false;
  } else return false;

  const { patch } = value;
  if (baseline) return patch === null;
  return record(patch) && hasKeys(patch, ["binding", "slot", "expected", "value"]) &&
    nonempty(patch.binding) && nonempty(patch.slot) && nonempty(patch.expected) &&
    typeof patch.value === "string";
}

/** JSON.parse keeps the last of repeated keys, so scan text it has already accepted. */
function repeatsKey(json: string): boolean {
  const open: Set<string>[] = [];
  for (const [token, key] of json.matchAll(/("[^"\\]*(?:\\.[^"\\]*)*")(?:\s*:)?|[{}]/g)) {
    if (token === "{") open.push(new Set());
    else if (token === "}") open.pop();
    else if (token.endsWith(":")) {
      const name: string = JSON.parse(key);
      if (open.at(-1)!.has(name)) return true;
      open.at(-1)!.add(name);
    }
  }
  return false;
}

/** @internal Apply the normal local planner response checks. */
export function decodeDecision(payload: string): Decision {
  const failure = new PlannerUnavailable("local replay planner returned an incompatible decision");
  let value: unknown;
  try {
    value = JSON.parse(payload);
  } catch {
    throw failure;
  }
  if (repeatsKey(payload) || !record(value) || value.format !== format) throw failure;
  if (value.ok === false && hasKeys(value, ["format", "ok", "code"]) &&
      typeof value.code === "string" && errorCodes.has(value.code)) {
    return { format, ok: false, code: value.code };
  }
  if (value.ok !== true || !hasKeys(value, ["format", "ok", "actions", "inferences"])) throw failure;
  const { actions, inferences } = value;
  if (!Array.isArray(actions) || actions.length < 1 || actions.length > 2 ||
      typeof inferences !== "number" || !Number.isSafeInteger(inferences) ||
      inferences < actions.length || inferences > maxInferences ||
      inferences % actions.length !== 0) throw failure;

  const candidate: unknown = actions.at(-1);
  if (!validAction(candidate, false) ||
      (candidate.kind === "infer_one" && inferences !== actions.length)) throw failure;
  if (actions.length === 1) return { format, ok: true, inferences, actions: [candidate] };
  const baseline: unknown = actions[0];
  if (!validAction(baseline, true) || baseline.kind !== candidate.kind ||
      (baseline.kind === "run_root" && candidate.kind === "run_root" &&
        baseline.build !== candidate.build)) throw failure;
  return { format, ok: true, inferences, actions: [baseline, candidate] };
}
