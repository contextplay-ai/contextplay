/** Opt-in, single-dispatch accounting for operator-controlled experiment providers. */
import {execFile} from "node:child_process";
import {isAbsolute} from "node:path";
import {canonical, digest} from "./index.js";

/** Trusted host inputs. The child receives only the selected public verification key. */
export interface DispatchHost {
  executable: string;
  config: string;
  /** Independently verified SHA-256 of the exact operator policy bytes. */
  configSha256?: string;
  reconcileKeyEnv: string;
  provider: string;
  model: string;
  endpoint: string;
}

/** Use the same run ID and complete, immutable plan on every retry and in both arms. */
export interface DispatchCall {
  runId: string;
  scope: "prompt" | "agent" | "downstream" | "workflow";
  arm: "candidate" | "baseline";
  step: string;
  visit: number;
  plan: unknown;
  maxInputTokens: number;
  maxOutputTokens: number;
}

export interface Metered<T> {
  value: T;
  inputTokens: number;
  outputTokens: number;
}

export class DispatchError extends Error {
  constructor(readonly code: string, readonly uncertain: boolean) {
    super(code);
  }
}

const errors = new Set([
  "INVALID_REQUEST", "INVALID_CONFIG", "STORAGE_ERROR", "LEDGER_MISSING", "LEDGER_EXISTS",
  "POLICY_MISMATCH", "RUN_MISMATCH", "REQUEST_MISMATCH", "DISPATCH_BLOCKED", "BUDGET_EXHAUSTED",
  "STALE_FENCE", "USAGE_MISMATCH", "INVALID_PROOF", "EVIDENCE_REUSED", "RATE_LIMITED",
]);
const transport = () => new DispatchError("DISPATCH_UNAVAILABLE", true);
const ambiguous = () => new DispatchError("DISPATCH_UNCERTAIN", true);

type Reply = Record<string, unknown>;

function validateReply(output: string, exit: string | number | undefined): Reply {
  let value: Reply;
  try {
    value = JSON.parse(output);
    if (!value || typeof value !== "object" || Array.isArray(value) ||
        canonical(value) !== output.trim()) throw transport();
  } catch {
    throw transport();
  }
  if (exit === 2 && value.ok === false && Object.keys(value).length === 2 &&
      typeof value.code === "string" && errors.has(value.code)) {
    throw new DispatchError(value.code, value.code === "DISPATCH_BLOCKED");
  }
  if (exit !== 0 || value.ok !== true) throw transport();
  return value;
}

function checkPermit(reply: Reply): {intent: string; fence: string; deadline: number} {
  const {intent, fence, expires_at: expiry} = reply;
  if (Object.keys(reply).length !== 4 || typeof intent !== "string" ||
      !/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(intent) ||
      typeof fence !== "string" || !/^[a-f0-9]{64}$/.test(fence) ||
      typeof expiry !== "number" || !Number.isSafeInteger(expiry) ||
      expiry * 1000 <= Date.now() || expiry * 1000 > Date.now() + 86_400_000) throw transport();
  return {intent, fence, deadline: expiry * 1000};
}

/** Keep raw provider payloads in the application. Only hashes and accounting enter the ledger. */
export class DispatchLedger {
  readonly #host: Readonly<DispatchHost>;

  constructor(host: DispatchHost) {
    if (!isAbsolute(host.executable) || !isAbsolute(host.config) ||
        !/^[A-Z_][A-Z_0-9]{0,127}$/.test(host.reconcileKeyEnv)) {
      throw new TypeError("expected trusted absolute dispatch paths and public key variable");
    }
    if (host.configSha256 !== undefined &&
        (typeof host.configSha256 !== "string" || !/^[0-9a-f]{64}$/.test(host.configSha256))) {
      throw new TypeError("expected lowercase operator policy SHA-256");
    }
    this.#host = Object.freeze({...host});
  }

  async #command(body: Record<string, unknown>): Promise<Reply> {
    const {executable, config, reconcileKeyEnv} = this.#host;
    const key = process.env[reconcileKeyEnv];
    if (!key || !/^[A-Za-z0-9+/]{43}=$/.test(key) || Buffer.from(key, "base64").toString("base64") !== key) {
      throw new DispatchError("INVALID_CONFIG", false);
    }
    const json = canonical(body);
    if (Buffer.byteLength(json) > 16_384) throw new DispatchError("INVALID_REQUEST", false);
    const result = await new Promise<{stdout: string; exit: string | number | undefined}>((resolve, reject) => {
      const args = ["--config", config];
      if (this.#host.configSha256) args.push("--expected-config-sha256", this.#host.configSha256);
      const child = execFile(executable, args, {
        env: {[reconcileKeyEnv]: key}, encoding: "utf8", timeout: 10_000, maxBuffer: 16_384,
        killSignal: "SIGKILL",
      }, (error, stdout) => resolve({stdout, exit: error ? error.code ?? undefined : 0}));
      child.stdin!.on("error", () => reject(transport()));
      child.stdin!.end(json);
    }).catch(() => { throw transport(); });
    return validateReply(result.stdout, result.exit);
  }

  /**
   * Make one bounded call and expose the value only after the broker accepts its usage.
   * The trusted provider must send the canonical JSON body unchanged, honor cancellation,
   * disable retries and enforce the requested limits.
   */
  async invoke<Q, T>(
    call: DispatchCall,
    request: Q,
    send: (body: Q, signal: AbortSignal, intent: string) => Promise<Metered<T>>,
    signal?: AbortSignal,
  ): Promise<T> {
    signal?.throwIfAborted();
    const {provider, model, endpoint} = this.#host;
    // Snapshot the submitted JSON before asynchronous admission, including nested arrays.
    const encoded = canonical(request);
    const body: Q = JSON.parse(encoded);
    const {intent, fence, deadline} = checkPermit(await this.#command({
      op: "reserve", run_id: call.runId, scope: call.scope, arm: call.arm, step: call.step,
      visit: call.visit, run_digest: digest(call.plan), request_digest: digest(body),
      request_bytes: Buffer.byteLength(encoded, "utf8"),
      provider, model, endpoint, max_input_tokens: call.maxInputTokens,
      max_output_tokens: call.maxOutputTokens,
    }));
    const controller = new AbortController();
    const cancel = () => controller.abort();
    const timer = setTimeout(cancel, Math.max(0, deadline - Date.now()));
    signal?.addEventListener("abort", cancel, {once: true});
    try {
      if (signal?.aborted || Date.now() >= deadline) throw ambiguous();
      const cancelled = new Promise<never>((_, reject) => {
        controller.signal.addEventListener("abort", () => reject(ambiguous()), {once: true});
      });
      const reply = await Promise.race([send(body, controller.signal, intent), cancelled]);
      const {inputTokens, outputTokens, value} = reply;
      if (controller.signal.aborted || Date.now() >= deadline ||
          !Number.isSafeInteger(inputTokens) || inputTokens < 0 ||
          !Number.isSafeInteger(outputTokens) || outputTokens < 0) throw ambiguous();
      const confirmation = await this.#command({
        op: "complete", intent, fence, input_tokens: inputTokens, output_tokens: outputTokens,
      });
      if (Object.keys(confirmation).length !== 2 || confirmation.state !== "completed") throw ambiguous();
      if (signal?.aborted) signal.throwIfAborted();
      return value;
    } catch {
      // Loss of this acknowledgement still leaves a durable pending reservation until expiry.
      await this.#command({op: "uncertain", intent, fence}).catch(() => {});
      signal?.throwIfAborted();
      throw ambiguous();
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener("abort", cancel);
    }
  }
}
