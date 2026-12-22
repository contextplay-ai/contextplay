import {SigningTrust} from "./trust.js";
export {SigningTrust};
import { AsyncLocalStorage } from "node:async_hooks";
import { createHash, createPublicKey, randomUUID, verify, type KeyObject } from "node:crypto";
import { types } from "node:util";

export const binding = "slides/title";
export const target = `${binding}#title.instruction`;
export type Bundle = Readonly<Record<string, Readonly<Record<string, unknown>>>>;
export type Sources = Readonly<{topic: string; audience: string}>;
export type Request = {
  model: "offline";
  messages: Array<{role: "system" | "user"; content: string}>;
};

function object(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null &&
    [Object.prototype, null].includes(Object.getPrototypeOf(value));
}

function validString(value: string): void {
  if (/[\uD800-\uDFFF]/u.test(value)) throw new TypeError("canonical JSON requires valid Unicode");
}

/** Render RFC 8785 JSON with exact UTF-16 property order. */
export function canonical(value: unknown): string {
  if (value === null || typeof value === "boolean") return JSON.stringify(value);
  if (typeof value === "number" && Number.isFinite(value)) {
    if (Number.isInteger(value) && Math.abs(value) > Number.MAX_SAFE_INTEGER && Math.abs(value) < 1e21) {
      throw new TypeError("ambiguous interoperable integer");
    }
    return JSON.stringify(value);
  }
  if (typeof value === "string") {
    validString(value);
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) return `[${Array.from(value, canonical).join(",")}]`;
  if (object(value)) {
    return `{${Object.keys(value).sort().map((key) =>
      `${canonical(key)}:${canonical(value[key])}`).join(",")}}`;
  }
  throw new TypeError("canonicalization requires a JSON value");
}

/** Compute the shared SHA-256 revision or artifact identity. */
export function digest(value: unknown): string {
  return createHash("sha256").update(canonical(value)).digest("hex");
}

function hasOnly(value: unknown, keys: string[]): value is Record<string, unknown> {
  return object(value) && Object.keys(value).length === keys.length &&
    keys.every((key) => Object.hasOwn(value, key));
}

function validBundle(value: unknown): asserts value is Bundle {
  if (!object(value) || !Object.values(value).every(object)) {
    throw new TypeError("invalid binding release");
  }
  canonical(value);
}

function freezeJson(value: unknown): void {
  if (Array.isArray(value) || object(value)) {
    Object.values(value).forEach(freezeJson);
    Object.freeze(value);
  }
}

/** Render the registered slide request with data in separate user messages. */
export function render(step: string, recipe: Readonly<Record<string, unknown>>,
                       sources: Readonly<Record<string, unknown>>): Request {
  const {instruction} = recipe;
  if (typeof instruction !== "string") throw new TypeError("instruction required");
  const messages: Request["messages"] = [{role: "system", content: instruction}];
  if (step === "outline" && typeof sources.brief === "string" &&
      sources.brief.trim() && [...sources.brief].length <= 512) {
    messages.push({role: "user", content: sources.brief});
  } else if (step === "title" && hasOnly(sources, ["topic", "audience"]) &&
    typeof sources.topic === "string" && typeof sources.audience === "string" &&
    sources.topic.trim() && [...sources.topic].length <= 256 &&
    sources.audience.trim() && [...sources.audience].length <= 128) {
    if (recipe.include_audience) messages.push({role: "user", content: "Audience: " + sources.audience});
    messages.push({role: "user", content: sources.topic});
  } else {
    throw new TypeError("invalid registered slide step or bindings");
  }
  return {model: "offline", messages};
}

export type Edit = Readonly<{step: string; field: string; value: unknown}>;
export type Snapshot<Inputs, Payload> = {
  step: string; inputs: Inputs; request?: Payload; release?: string;
};
type Call<Inputs, Payload, Response> = Snapshot<Inputs, Payload> & {response: Response};
type Arm<Inputs, Payload, Response, Result> = {
  scope: "prompt" | "workflow";
  revision: string;
  result: Response | Result;
  calls: Call<Inputs, Payload, Response>[];
  visited: boolean | null;
};

function valueType(value: unknown): string {
  return value === null ? "null" : Array.isArray(value) ? "array" : typeof value;
}

function requireSync(callback: unknown, name: string): void {
  if (typeof callback !== "function" || types.isAsyncFunction(callback) ||
      types.isGeneratorFunction(callback) ||
      ["[object AsyncFunction]", "[object GeneratorFunction]", "[object AsyncGeneratorFunction]"]
        .includes(Object.prototype.toString.call(callback))) {
    throw new TypeError(`${name} must be a synchronous callback`);
  }
}

function completed<T>(value: T, name: string): T {
  if (types.isPromise(value)) {
    void Promise.prototype.then.call(value, undefined, () => {});
    throw new TypeError(`${name} must return a synchronous result`);
  }
  if (types.isGeneratorObject(value) || (value !== null &&
      (typeof value === "object" || typeof value === "function") &&
      typeof (value as {then?: unknown}).then === "function")) {
    throw new TypeError(`${name} must return a synchronous result`);
  }
  return value;
}

function experimentCopy<T>(value: T): T {
  const copied = structuredClone(value);
  const seen = new Set<object>();
  const pending: unknown[] = [copied];
  while (pending.length) {
    const item = pending.pop();
    if (item === null || typeof item !== "object" || seen.has(item)) continue;
    seen.add(item);
    if (types.isSharedArrayBuffer(item) || item instanceof WebAssembly.Memory ||
        (ArrayBuffer.isView(item) && types.isSharedArrayBuffer(item.buffer))) {
      throw new TypeError("experiment values must not contain shared memory");
    }
    if (item instanceof Map) {
      for (const [key, entry] of item) pending.push(key, entry);
    } else if (item instanceof Set) {
      for (const entry of item) pending.push(entry);
    } else if (!ArrayBuffer.isView(item)) {
      for (const descriptor of Object.values(Object.getOwnPropertyDescriptors(item))) {
        if ("value" in descriptor) pending.push(descriptor.value);
      }
    }
  }
  return copied;
}

/** Run a binding edit through caller-owned application functions. */
export class Experiment<Inputs, Payload, Response, Entry, Result> {
  readonly #release: Bundle;

  constructor(
    release: Bundle,
    readonly render: (step: string, recipe: Record<string, unknown>, inputs: Inputs) => Payload,
    readonly infer: (step: string, request: Payload) => Response,
    readonly workflow: (entry: Entry, invoke: (step: string, inputs: Inputs) => Response) => Result,
  ) {
    validBundle(release);
    this.#release = structuredClone(release);
  }

  get release(): Bundle {
    return structuredClone(this.#release);
  }

  run(scope: "prompt" | "workflow", edit?: Edit, options: {
    entry?: Entry; snapshot?: Snapshot<Inputs, Payload>; compare?: boolean;
  } = {}): {
    candidate: Arm<Inputs, Payload, Response, Result>;
    baseline?: Arm<Inputs, Payload, Response, Result>;
  } {
    const {compare = false} = options;
    if (typeof compare !== "boolean") throw new TypeError("compare must be a boolean");
    let entry: Entry | undefined;
    let snapshot: Snapshot<Inputs, Payload> | undefined;
    if (scope === "prompt") {
      const selected = options.snapshot;
      if (!selected || !Object.hasOwn(selected, "inputs")) throw new Error("prompt invocation inputs required");
      snapshot = experimentCopy(selected);
    } else if (scope === "workflow") {
      const selected = options.entry;
      if (selected === undefined || selected === null) throw new Error("workflow entry required");
      entry = experimentCopy(selected);
    } else {
      throw new Error("choose prompt or workflow");
    }
    const pinnedEdit = experimentCopy(edit);
    const render = this.render;
    const infer = this.infer;
    const workflow = scope === "workflow" ? this.workflow : undefined;
    requireSync(render, "render");
    requireSync(infer, "infer");
    if (scope === "workflow") requireSync(workflow, "workflow");

    const original = this.#release;
    const originalRevision = digest(original);
    const draft: Record<string, Record<string, unknown>> = structuredClone(original);
    if (pinnedEdit) {
      if (!Object.hasOwn(draft, pinnedEdit.step) || !Object.hasOwn(draft[pinnedEdit.step], pinnedEdit.field)) {
        throw new Error("unknown step or field");
      }
      if (valueType(pinnedEdit.value) !== valueType(draft[pinnedEdit.step][pinnedEdit.field])) {
        throw new TypeError("incompatible field type");
      }
      draft[pinnedEdit.step] = {...draft[pinnedEdit.step], [pinnedEdit.field]: pinnedEdit.value};
    }
    digest(draft);
    let verifiedRequest: {request: Payload} | undefined;
    if (snapshot) {
      if (!Object.hasOwn(original, snapshot.step) || (pinnedEdit && snapshot.step !== pinnedEdit.step)) {
        throw new Error("wrong selected step");
      }
      if (Object.hasOwn(snapshot, "request") || Object.hasOwn(snapshot, "release")) {
        if (snapshot.release !== originalRevision) throw new Error("release mismatch");
        const rebuilt = experimentCopy(completed(render.call(
          this, snapshot.step, structuredClone(original[snapshot.step]), experimentCopy(snapshot.inputs)
        ), "render"));
        if (!Object.hasOwn(snapshot, "request") || digest(rebuilt) !== digest(snapshot.request)) {
          throw new Error("original request cannot be reconstructed");
        }
        verifiedRequest = {request: rebuilt};
      }
    }
    const execute = (plan: Bundle): Arm<Inputs, Payload, Response, Result> => {
      const revision = digest(plan);
      const calls: Call<Inputs, Payload, Response>[] = [];
      let closed = false;
      const state: {failure?: {error: unknown}} = {};
      const checkFailure = (): void => {
        if (state.failure) throw state.failure.error;
      };
      const invoke = (step: string, inputs: Inputs): Response => {
        if (closed) throw new Error("experiment arm is closed");
        checkFailure();
        try {
          if (!Object.hasOwn(plan, step)) throw new Error("unknown workflow step");
          const capturedInputs = experimentCopy(inputs);
          const request = verifiedRequest && revision === originalRevision ?
            experimentCopy(verifiedRequest.request) : experimentCopy(completed(render.call(
              this, step, structuredClone(plan[step]), experimentCopy(capturedInputs)
            ), "render"));
          const providerRequest = experimentCopy(request);
          // A renderer can reenter invoke and catch an inner failure.
          checkFailure();
          const response = completed(infer.call(this, step, providerRequest), "infer");
          calls.push({step, inputs: capturedInputs, request, response: experimentCopy(response), release: revision});
          return response;
        } catch (error) {
          state.failure ??= {error};
          throw error;
        }
      };
      let result: Result | Response;
      try {
        result = snapshot ? invoke(snapshot.step, snapshot.inputs) :
          workflow!.call(this, experimentCopy(entry as Entry), invoke);
      } finally {
        closed = true;
      }
      try {
        if (!snapshot) completed(result, "workflow");
      } catch (error) {
        checkFailure();
        throw error;
      }
      checkFailure();
      return {scope, revision, calls, result: experimentCopy(result),
        visited: pinnedEdit ? calls.some((call) => call.step === pinnedEdit.step) : null};
    };
    if (compare) return {baseline: execute(original), candidate: execute(draft)};
    return {candidate: execute(draft)};
  }
}

export type Scope = Readonly<{tenant: string; project: string; channel: string}>;
export type Manifest = Scope & Readonly<{
  format?: 2;
  key_id?: string;
  issued_at?: number;
  epoch?: number;
  generation: number;
  revision: string;
  bundle: Bundle;
  expires_at: number;
}>;

function base64(value: string, length: number): Buffer {
  const bytes = Buffer.from(value, "base64");
  if (bytes.byteLength !== length || value !== bytes.toString("base64")) {
    throw new TypeError("invalid standard-base64 key or signature");
  }
  return bytes;
}

/** Keep verified immutable release pins in local memory. */
export class ManifestCache {
  readonly #scope: Scope;
  readonly #key: KeyObject | SigningTrust;
  #current?: Manifest;
  #signature = "";

  constructor(scope: Scope, key: string | SigningTrust) {
    this.#scope = Object.freeze({ ...scope });
    const prefix = Buffer.from("302a300506032b6570032100", "hex");
    this.#key = key instanceof SigningTrust ? key : createPublicKey({key: Buffer.concat([prefix, base64(key, 32)]), format: "der", type: "spki"});
  }

  refresh(envelope: unknown, now = Date.now() / 1000): Manifest {
    if (!Number.isFinite(now) || now < 0) throw new Error("invalid clock");
    const extra = this.#key instanceof SigningTrust ? ["format","epoch","key_id","issued_at"] : [];
    if (!hasOnly(envelope, ["payload", "signature"]) || typeof envelope.signature !== "string" ||
        !hasOnly(envelope.payload, ["tenant", "project", "channel", "generation", "revision", "bundle", "expires_at", ...extra])) {
      throw new TypeError("invalid release envelope");
    }
    const bytes = Buffer.from(canonical(envelope.payload));
    const claims = JSON.parse(bytes.toString()) as Record<string, unknown>;
    const signature = base64(envelope.signature, 64);
    if (this.#key instanceof SigningTrust) {
      this.#key.verify(claims.key_id, claims.epoch, "manifest", bytes, signature);
      if (claims.format !== 2 || typeof claims.issued_at !== "number" || !Number.isSafeInteger(claims.issued_at)
        || claims.issued_at < 0 || claims.issued_at > now) throw new Error("invalid manifest issuance");
      if (this.#current && (this.#current.epoch ?? 0) > (claims.epoch as number)) throw new Error("signing epoch regressed");
    } else if (!verify(null, bytes, this.#key, signature)) throw new Error("invalid manifest signature");
    if (claims.tenant !== this.#scope.tenant || claims.project !== this.#scope.project ||
        claims.channel !== this.#scope.channel) throw new Error("manifest scope mismatch");
    validBundle(claims.bundle);
    if (claims.revision !== digest(claims.bundle)) throw new Error("manifest revision mismatch");
    const {generation, expires_at} = claims;
    if (typeof generation !== "number" || !Number.isSafeInteger(generation) || generation < 0 ||
        typeof expires_at !== "number" || !Number.isSafeInteger(expires_at) || expires_at <= now) {
      throw new Error("expired or invalid manifest");
    }
    const previous = this.#current;
    if (previous && (previous.generation > generation ||
        (previous.generation === generation && previous.revision !== claims.revision))) {
      throw new Error("manifest generation regressed or was reused");
    }
    if (previous && previous.generation === generation && previous.expires_at > expires_at
      && previous.key_id === claims.key_id && previous.epoch === claims.epoch) return previous;
    const bundle = structuredClone(claims.bundle);
    freezeJson(bundle);
    this.#signature = signature.toString("base64");
    return this.#current = Object.freeze({
      ...this.#scope, generation, expires_at, revision: claims.revision as string,
      ...(this.#key instanceof SigningTrust ? {
        format: 2 as const, key_id: claims.key_id as string, epoch: claims.epoch as number, issued_at: claims.issued_at as number,
      } : {}),
      bundle,
    });
  }

  #snapshot() {
    if (!(this.#key instanceof SigningTrust)) throw new Error("named signing trust required for snapshots");
    return {kind:"channel-lease-v1",trust:this.#key.fingerprint(),pin:{payload:this.resolve(),signature:this.#signature}};
  }

  /** Write a verified channel lease and return the digest for separate trusted storage. */
  async saveSnapshot(path: string, key: string): Promise<string> {
    const {writeSnapshot} = await import("./snapshot.js");
    const value = this.#snapshot();
    const receipt = await writeSnapshot(path,key,value);
    if (canonical(this.#snapshot()) !== canonical(value)) throw new Error("release state changed while writing snapshot");
    return receipt;
  }

  /** Verify and restore an unexpired channel into a new cache. */
  static async fromSnapshot(scope: Scope, trust: SigningTrust, path: string, key: string,
                            expectedDigest: string): Promise<ManifestCache> {
    const {readSnapshot} = await import("./snapshot.js");
    const value = await readSnapshot(path,key,expectedDigest);
    if (!hasOnly(value,["kind","trust","pin"]) || value.kind !== "channel-lease-v1" || value.trust !== trust.fingerprint()) {
      throw new Error("invalid release snapshot or changed signing trust");
    }
    const cache = new ManifestCache(scope,trust);
    cache.refresh(value.pin);
    return cache;
  }

  checkSigner(manifest: Manifest, now = Date.now() / 1000): void {
    if (!Number.isFinite(now) || now < 0 || manifest.expires_at <= now) throw new Error("manifest expired or invalid clock");
    if (manifest.issued_at !== undefined && now < manifest.issued_at) throw new Error("manifest issued in the future");
    if (this.#key instanceof SigningTrust && !this.#key.active(manifest.key_id)) throw new Error("retired signing key");
  }

  resolve(now = Date.now() / 1000): Manifest {
    if (!this.#current || this.#current.expires_at <= now) throw new Error("no unexpired verified release");
    this.checkSigner(this.#current, now);
    return this.#current;
  }
}

type CaptureInvocation = Record<string, unknown> & {
  run_id: string; path: string; step: string; turn: number; attempt: number; release: string;
  fidelity: "metadata" | "exact";
};
export type CaptureEvent = {id: string; invocation: CaptureInvocation};
export type Sink<T = CaptureEvent> = (events: T[]) => Promise<void>;

/** Encoded UTF-8 byte limits with the defaults and ranges of the Python DeliveryPolicy. */
export type DeliveryPolicy = Readonly<{
  max_event_bytes?: number; max_queue_bytes?: number; max_batch_bytes?: number;
}>;
type Encoded = {event: unknown; bytes: number};
type Admitted = {body: Encoded; metadata?: Encoded};

/** Run one bounded asynchronous collector in the background. */
export class Delivery<T = CaptureEvent> {
  readonly #queue: Admitted[] = [];
  readonly #limits: Required<DeliveryPolicy>;
  #bytes = 0;
  #dropped = 0;
  #failed = 0;
  #delivered = 0;
  #shed = 0;
  #rejected = 0;
  /** The shedding and rejection counters appear once they are nonzero, as in Python. */
  metrics(): {
    queue_events: number; metadata_dropped: number; export_failed: number; delivered: number;
    payload_shed?: number; rejected_unsafe_or_oversize?: number;
  } {
    return {queue_events: this.#queue.length, metadata_dropped: this.#dropped,
      export_failed: this.#failed, delivered: this.#delivered,
      ...(this.#shed && {payload_shed: this.#shed}),
      ...(this.#rejected && {rejected_unsafe_or_oversize: this.#rejected})};
  }
  #work?: Promise<void>;
  #closed = false;
  constructor(readonly sink: Sink<T>, readonly capacity = 64, readonly batch = 8, policy: DeliveryPolicy = {}) {
    if (!Number.isSafeInteger(capacity) || !Number.isSafeInteger(batch) || batch < 1 || capacity < batch) {
      throw new Error("invalid exporter capacity or batch size");
    }
    const {max_event_bytes = 65_536, max_queue_bytes = 1_048_576, max_batch_bytes = 524_288, ...unknown} = policy;
    const within = (value: number, maximum: number) => Number.isSafeInteger(value) && value >= 256 && value <= maximum;
    if (Object.keys(unknown).length || !within(max_event_bytes, 524_288) || !within(max_queue_bytes, 67_108_864) ||
        !within(max_batch_bytes, 1_048_576) || max_event_bytes > Math.min(max_queue_bytes, max_batch_bytes)) {
      throw new Error("invalid delivery policy");
    }
    this.#limits = {max_event_bytes, max_queue_bytes, max_batch_bytes};
  }

  /** Queue a detached copy, or its metadata when the full event is unsafe or does not fit. */
  offer(event: T): boolean {
    const {max_event_bytes, max_queue_bytes} = this.#limits;
    let metadata = encodeEvent(() => metadataFallback(event), max_event_bytes);
    let body = encodeEvent(() => event, max_event_bytes);
    if (!body && metadata) {
      this.#shed++;
      [body, metadata] = [metadata, undefined];
    }
    if (!body) {
      this.#rejected++;
      return false;
    }
    if (this.#closed || this.#queue.length >= this.capacity) {
      this.#dropped++;
      if (metadata) this.#shed++;
      return false;
    }
    if (metadata && this.#bytes + body.bytes + metadata.bytes > max_queue_bytes) {
      this.#shed++;
      [body, metadata] = [metadata, undefined];
    }
    for (const pending of this.#queue) {
      if (this.#bytes + body.bytes <= max_queue_bytes) break;
      if (!pending.metadata) continue;
      this.#bytes -= pending.body.bytes;
      pending.body = pending.metadata;
      pending.metadata = undefined;
      this.#shed++;
    }
    if (this.#bytes + body.bytes > max_queue_bytes) {
      this.#dropped++;
      return false;
    }
    this.#queue.push({body, metadata});
    this.#bytes += body.bytes + (metadata?.bytes ?? 0);
    this.#work ??= new Promise<void>((resolve) => setImmediate(resolve)).then(async () => {
      while (this.#queue.length) {
        const events = this.#take();
        try {
          await this.sink(events);
          this.#delivered += events.length;
        } catch {
          this.#failed += events.length;
          // Application calls remain independent of capture delivery.
        }
      }
      this.#work = undefined;
    });
    return true;
  }

  #take(): T[] {
    let count = 0, size = 0;
    for (const {body} of this.#queue.slice(0, this.batch)) {
      if (size + body.bytes > this.#limits.max_batch_bytes) break;
      size += body.bytes;
      count++;
    }
    return this.#queue.splice(0, count).map(({body, metadata}) => {
      this.#bytes -= body.bytes + (metadata?.bytes ?? 0);
      return body.event as T;
    });
  }

  async close(): Promise<void> {
    this.#closed = true;
    await this.#work;
  }
}

/** Create an authenticated collector sink with a bounded request lifetime. */
export function httpSink<T = CaptureEvent>(url: string, token?: string, producer?: string): Sink<T> {
  if (producer !== undefined && !validTraceLabel(producer)) throw new Error("invalid producer identity");
  const target = new URL(url);
  if (target.username || target.password || target.search || target.hash ||
      !(target.protocol === "https:" || (target.protocol === "http:" &&
        ["localhost","127.0.0.1","[::1]"].includes(target.hostname)))) {
    throw new Error("capture sink requires HTTPS or an HTTP loopback endpoint");
  }
  return async (events) => {
    const headers: Record<string, string> = {"Content-Type": "application/json", "Idempotency-Key": randomUUID()};
    if (token) headers.Authorization = `Bearer ${token}`;
    const response = await fetch(url, {
      method: "POST", headers, body: JSON.stringify({events, producer}), signal: AbortSignal.timeout(2000),
      redirect: "error",
    });
    await response.body?.cancel();
    if (!response.ok) throw new Error("capture delivery failed");
  };
}

const credentials = new Set([
  "authorization", "proxyauthorization", "apikey", "xapikey", "accesstoken", "refreshtoken",
  "password", "secret", "cookie", "setcookie", "headers", "credentials", "clientsecret",
  "sessiontoken", "token", "reasoning", "thinking", "chainofthought", "thought", "thoughtsignature",
]);
// Same credential text and reasoning-block rules as the Python capture path.
// Python also counts U+001C to U+001F and U+0085 as whitespace, but not U+FEFF.
const privateTextBody = /(?:Bearer[\s\x1c-\x1f\x85]+[\S\uFEFF]|sk-[A-Za-z0-9_-]{12,}|AIza[A-Za-z0-9_-]{20,})/giu;
// Like Python's pattern: a credential counts unless an ASCII word character precedes it. A \b under /iu
// would also treat U+017F and U+212A as letters, and regex modifiers need Node 23.
const privateText = {test(text: string): boolean {
  for (let from = 0; ; ) {
    privateTextBody.lastIndex = from;
    const found = privateTextBody.exec(text);
    if (!found) return false;
    if (found.index === 0 || !/[A-Za-z0-9_]/.test(text[found.index - 1]!)) return true;
    from = found.index + 1;
  }
}};

function privateField(key: string, value: unknown): boolean {
  return credentials.has(key.toLowerCase().replace(/[^a-z0-9]/g, "")) ||
    (key === "type" && typeof value === "string" && /reasoning|thinking|thought|redacted/iu.test(value));
}

function sanitized(value: unknown, depth = 0, budget = {nodes: 4096, bytes: 65536}): unknown {
  if (depth >= 12 || --budget.nodes < 0) throw new Error("capture depth limit");
  if (typeof value === "string") {
    const size = Buffer.byteLength(value);
    budget.bytes -= size;
    if (size > 8192 || budget.bytes < 0 || privateText.test(value)) {
      throw new Error("capture string limit or credential");
    }
    return value;
  }
  if (value === null || typeof value === "boolean" || (typeof value === "number" && Number.isFinite(value))) return value;
  if (Array.isArray(value) && value.length <= 64) return Array.from(value, (item) => sanitized(item, depth + 1, budget));
  if (object(value) && Object.keys(value).length <= 64) {
    return Object.fromEntries(Object.entries(Object.getOwnPropertyDescriptors(value)).map(([key, descriptor]) => {
      if (!("value" in descriptor) || key.length > 128 || privateField(key, descriptor.value)) {
        throw new Error("credential or accessor");
      }
      return [key, sanitized(descriptor.value, depth + 1, budget)];
    }));
  }
  throw new Error("opaque or oversized capture value");
}

const invocationMetadata = new Set([
  "run_id", "path", "step", "turn", "attempt", "release", "request_hash", "status",
  "boundary", "format", "task", "parents", "fidelity",
]);
const observationMetadata = new Set([
  "format", "id", "run_id", "invocation_id", "attempt", "framework", "kind", "boundary",
  "fidelity", "path", "status", "duration_ms", "parent_id", "task_id", "checkpoint_id",
  "source", "request_digest", "messages_digest", "requested_model", "observed_model", "session_id",
  "native_event_id",
]);

/** Copy JSON data within the traversal limits of the Python delivery encoder. */
function detached(value: unknown, depth: number, budget: {nodes: number; size: number}): unknown {
  if (--budget.nodes < 0 || depth > 12) throw new Error("event exceeds delivery limits");
  if (typeof value === "string") {
    if ((budget.size -= value.length) < 0) throw new Error("event exceeds delivery limits");
    validString(value);
    if (privateText.test(value)) throw new Error("credential text");
    return value;
  }
  if (value === null || typeof value === "boolean" || (typeof value === "number" && Number.isFinite(value))) return value;
  if (Array.isArray(value) && value.length <= 256) return Array.from(value, (item) => detached(item, depth + 1, budget));
  if (object(value)) {
    // Like JSON.stringify, omit undefined optional fields.
    const entries = Object.entries(value).filter(([, item]) => item !== undefined);
    if (entries.length > 256) throw new Error("event exceeds delivery limits");
    return Object.fromEntries(entries.map(([key, item]) => {
      if (key.length > 256 || [...key].length > 128 || privateField(key, item)) throw new Error("private or oversized key");
      validString(key);
      return [key, detached(item, depth + 1, budget)];
    }));
  }
  throw new Error("opaque event value");
}

/** Validate, detach and measure one event before it can enter the queue. */
function encodeEvent(read: () => unknown, limit: number): Encoded | undefined {
  try {
    const source = read();
    if (source === undefined) return undefined;
    const event = detached(source, 0, {nodes: 4096, size: limit});
    if (object(event)) {
      const {invocation} = event;
      if (object(invocation) && invocation.fidelity === "metadata" &&
          (Object.keys(event).some((key) => key !== "id" && key !== "invocation") ||
            Object.keys(invocation).some((key) => !invocationMetadata.has(key)))) return undefined;
      if (event.fidelity === "metadata" && Object.keys(event).some((key) => !observationMetadata.has(key))) return undefined;
    }
    const bytes = Buffer.byteLength(JSON.stringify(event));
    return bytes <= limit ? {event, bytes} : undefined;
  } catch {
    return undefined;
  }
}

/** Remove every recoverable field from an exact invocation. */
function metadataFallback(event: unknown): unknown {
  if (!object(event) || !object(event.invocation) || event.invocation.fidelity !== "exact") return undefined;
  const fields = Object.entries(event.invocation).filter(([key]) => invocationMetadata.has(key));
  return {id: event.id ?? null, invocation: {...Object.fromEntries(fields), fidelity: "metadata"}};
}

export type Invocation = Readonly<{
  path?: string; task?: string; turn?: number; attempt?: number; parents?: readonly string[];
}>;
export type CaptureOptions = {invocation?: Invocation; sources?: Sources};
export type Run = Readonly<{id: string; manifest?: Manifest; render(key: string, sources: Sources): Request}>;

/** Observe native provider calls and optionally consume signed managed releases. */
export class Lab {
  readonly #runs = new AsyncLocalStorage<Run>();
  readonly #invocations = new AsyncLocalStorage<Invocation>();
  constructor(
    readonly delivery: Delivery, readonly cache?: ManifestCache,
    readonly capture: "metadata" | "approved-fixtures" = "metadata",
  ) {}

  run<T>(callback: (run: Run) => T, id?: string): T {
    const parent = this.#runs.getStore();
    const manifest = parent ? parent.manifest : this.cache?.resolve();
    const cache = this.cache;
    if (manifest) cache?.checkSigner(manifest);
    const pin: Run = Object.freeze({
      id: id ?? parent?.id ?? randomUUID(),
      get manifest() {
        if (manifest) cache?.checkSigner(manifest);
        return manifest;
      },
      render(key: string, sources: Sources): Request {
        if (key !== binding || !manifest) throw new Error("managed binding is unavailable");
        cache?.checkSigner(manifest);
        return render("title", manifest.bundle.title, sources);
      },
    });
    return this.#runs.run(pin, callback, pin);
  }

  observe<T>(invocation: Invocation, callback: () => T): T {
    return this.#invocations.run(invocation, callback);
  }

  #start(request: unknown, options: CaptureOptions): CaptureEvent {
    const run = this.#runs.getStore();
    const manifest = run?.manifest;
    const identity = options.invocation ?? this.#invocations.getStore() ?? {};
    const path = identity.path ?? binding;
    const fields: CaptureInvocation = {
      run_id: run?.id ?? randomUUID(), path, step: path.split("/").at(-1) ?? path,
      turn: identity.turn ?? 1, attempt: identity.attempt ?? 1, release: manifest?.revision ?? "",
      fidelity: "metadata", boundary: "client_request", format: 1,
    };
    if (identity.task) fields.task = identity.task;
    if (identity.parents?.length) fields.parents = [...identity.parents];
    try {
      const safeRequest = sanitized(request);
      fields.request_hash = digest(safeRequest);
      if (this.capture === "approved-fixtures" && manifest && options.sources && path === binding) {
        const inputs = sanitized(options.sources);
        const rebuilt = render("title", manifest.bundle.title, options.sources);
        if (digest(rebuilt) === fields.request_hash) {
          fields.inputs = inputs;
          fields.request = safeRequest;
        }
      }
    } catch {
      // Unsupported capture values leave the native call independent of capture.
    }
    return {id: randomUUID(), invocation: fields};
  }

  #end(event: CaptureEvent, status: string, response?: unknown): void {
    const fields = event.invocation;
    fields.status = status;
    if (status === "complete" && fields.request && typeof response === "string") {
      try {
        fields.response = sanitized(response);
        fields.fidelity = "exact";
        const original = (fields.request as Request).messages[0].content;
        fields.slots = [{id: "title.instruction", pointer: "/messages/0/content", hash: digest(original)}];
      } catch {
        // Opaque responses retain metadata fidelity.
      }
    }
    if (fields.fidelity === "metadata") {
      delete fields.inputs;
      delete fields.request;
    }
    this.delivery.offer(event);
  }

  wrap<Req, Res>(client: {generate(request: Req): Promise<Res>}) {
    return {
      generate: async (request: Req, options: CaptureOptions = {}): Promise<Res> => {
        const event = this.#start(request, options);
        try {
          const result = await client.generate(request);
          this.#end(event, "complete", result);
          return result;
        } catch (error) {
          this.#end(event, error instanceof Error && error.name === "AbortError" ? "cancelled" : "error");
          throw error;
        }
      },
    };
  }

  wrapStream<Req, Chunk>(client: {stream(request: Req): AsyncIterable<Chunk>}) {
    const lab = this;
    return {
      async *stream(request: Req, options: CaptureOptions = {}): AsyncGenerator<Chunk> {
        const event = lab.#start(request, options);
        let status = "cancelled";
        try {
          yield* client.stream(request);
          status = "complete";
        } catch (error) {
          status = error instanceof Error && error.name === "AbortError" ? "cancelled" : "error";
          throw error;
        } finally {
          lab.#end(event, status);
        }
      },
    };
  }
}

export {
  PlatformAuthority, PlatformPin, PlatformRenderError, renderPlatformRequest, renderResolvedRequest, verifyPlatformAttestation,
  type PlatformScope, type PlatformInputs, type PlatformRequest, type PlatformRun,
} from "./platform.js";

export { ProviderReplayVault, normalizeCapturedRequest } from "./replay-capture.js";
export type { ReplayApproval, ReplayGrant, ReplayIntent, ReplayPlan, ReplaySource, ReplaySubstitution } from "./replay-capture.js";

import {validTraceLabel} from "./streams.js";
export { StreamObserver, type StreamEvent, type StreamPolicy, type StreamIdentity,
  type StreamPushHooks, type StreamPushResult } from "./streams.js";
