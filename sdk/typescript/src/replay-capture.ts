import { createHmac, randomBytes, randomUUID, timingSafeEqual } from "node:crypto";

import { canonical, digest } from "./index.js";

type Json = Record<string, unknown>;
type Access = "capture" | "inspect" | "replay" | "approve";
type Fidelity = "complete" | "incomplete" | "opaque";
export type ReplaySource = {
  id: string; version: string; value_digest: string; expires_at: number; occurrence?: number; rank?: number;
};
export type ReplayGrant = {
  subject: string; provider: string; runId: string; sources: string[]; operations: Access[];
  expiresAt: number; seal: string;
};
export type ReplaySubstitution = { pointer: string; expected_digest: string; value: unknown };
export type ReplayPlan = {
  captureId: string; fidelity: "complete" | "transformed"; native: Json; normalized: Json;
  substitutions: ReplaySubstitution[]; digest: string;
};
export type ReplayApproval = {
  captureId: string; planDigest: string; reviewer: string; expiresAt: number; seal: string;
};
export type ReplayIntent = {
  invocationId: string; attempt?: number; editable?: string[]; sources?: ReplaySource[];
  evidenceComplete?: boolean; ttl?: number;
};
type ReplayPort = (request: Json) => unknown | Promise<unknown>;
type Snapshot = {
  id: string; provider: string; runId: string; invocationId: string; attempt: number;
  expiresAt: number; sources: ReplaySource[]; fidelity: Fidelity; evidenceComplete: boolean;
  status: "complete" | "incomplete"; blockers: string[]; native?: Json; normalized?: Json;
  requestedModel?: string; observedModel?: string; requestDigest?: string; slots: Record<string, string>;
};

const secretFields = new Set([
  "authorization", "apikey", "xapikey", "accesstoken", "refreshtoken", "password", "secret", "cookie",
  "setcookie", "headers", "credentials", "clientsecret", "sessiontoken", "token", "reasoning",
  "thinking", "chainofthought", "thought", "thoughtsignature", "proxyauthorization",
]);
const externalFields = new Set([
  "conversation", "previous_response_id", "file_id", "image_url", "video_url", "audio_url",
  "file_url", "vector_store_ids", "remote_server_url", "mcp_server_url", "url", "uri",
]);
const labelPattern = /^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$/u;
// Python also counts U+001C to U+001F and U+0085 as whitespace, but not U+FEFF.
const secretTextBody = /(?:Bearer[\s\x1c-\x1f\x85]+[\S\uFEFF]|sk-[A-Za-z0-9_-]{12,}|AIza[A-Za-z0-9_-]{20,})/giu;
// Like Python's pattern: a credential counts unless an ASCII word character precedes it. A \b under /iu
// would also treat U+017F and U+212A as letters, and regex modifiers need Node 23.
const secretText = {test(text: string): boolean {
  for (let from = 0; ; ) {
    secretTextBody.lastIndex = from;
    const found = secretTextBody.exec(text);
    if (!found) return false;
    if (found.index === 0 || !/[A-Za-z0-9_]/.test(text[found.index - 1]!)) return true;
    from = found.index + 1;
  }
}};
const isRecord = (value: unknown): value is Json => typeof value === "object" && value !== null &&
  [null, Object.prototype].includes(Object.getPrototypeOf(value));
const id = (value: unknown): string | undefined =>
  typeof value === "string" && labelPattern.test(value) && !secretText.test(value) ? value : undefined;
const copy = <T>(value: T): T => JSON.parse(canonical(value)) as T;

function safe(value: unknown): unknown {
  const pending: Array<[unknown, number]> = [[value, 0]];
  let budget = 65_536;
  let visited = 0;
  while (pending.length) {
    const [item, depth] = pending.pop()!;
    if (++visited > 4096 || depth > 12) throw new Error("request exceeds capture limits");
    if (typeof item === "string") {
      const size = Buffer.byteLength(item);
      budget -= size;
      if (size > 8192 || budget < 0 || secretText.test(item)) throw new Error("private or oversized request");
    } else if (Array.isArray(item)) {
      if (item.length > 64) throw new Error("request exceeds capture limits");
      pending.push(...item.map((entry): [unknown, number] => [entry, depth + 1]));
    } else if (isRecord(item)) {
      const entries = Object.entries(item);
      if (entries.length > 64) throw new Error("request exceeds capture limits");
      for (const [key, entry] of entries) {
        if (key.length > 128 || secretFields.has(key.toLowerCase().replace(/[^a-z0-9]/gu, "")) ||
            (key === "type" && typeof entry === "string" && /reasoning|thinking|thought|redacted/iu.test(entry))) {
          throw new Error("private or oversized request");
        }
        pending.push([entry, depth + 1]);
      }
    } else if (item !== null && typeof item !== "number" && typeof item !== "boolean") {
      throw new Error("opaque request");
    }
  }
  return copy(value);
}

/** Normalize text chat while preserving ordered native content parts and request extensions. */
export function normalizeCapturedRequest(request: Json): Json {
  if (typeof request.model !== "string" || !Array.isArray(request.messages) || !request.messages.length) {
    throw new Error("request is incomplete");
  }
  const toolCalls = new Set<string>();
  const completedTools = new Set<string>();
  const messages = request.messages.map((message: unknown): Json => {
    if (!isRecord(message) || typeof message.role !== "string" ||
        !["system", "developer", "user", "assistant", "tool", "function"].includes(message.role)) {
      throw new Error("unsupported message role");
    }
    if (message.tool_calls != null) {
      if (message.role !== "assistant" || !Array.isArray(message.tool_calls)) {
        throw new Error("tool call history is incomplete");
      }
      for (const call of message.tool_calls) {
        const identity = isRecord(call) ? call.id : undefined;
        if (typeof identity !== "string" || !identity || toolCalls.has(identity)) {
          throw new Error("tool call history is ambiguous");
        }
        toolCalls.add(identity);
      }
    }
    if (message.role === "tool") {
      const identity = message.tool_call_id;
      if (typeof identity !== "string" || !toolCalls.has(identity) || completedTools.has(identity)) {
        throw new Error("tool response lacks a unique preceding call");
      }
      completedTools.add(identity);
    }
    const { content, ...metadata } = message;
    if (typeof content === "string") return { ...metadata, parts: [{ type: "text", text: content }] };
    if (content === null) return { ...metadata, parts: null };
    if (Array.isArray(content) && content.every((part: unknown) => isRecord(part) && typeof part.type === "string")) {
      return { ...metadata, parts: content };
    }
    if (!Object.hasOwn(message, "content") && Array.isArray(message.tool_calls) && message.tool_calls.length) {
      return metadata;
    }
    throw new Error("unsupported content value");
  });
  const known = ["model", "tools", "tool_choice", "response_format", "format"];
  const fields = Object.fromEntries(Object.entries(request).filter(([name]) => known.includes(name)));
  const extensions = Object.fromEntries(Object.entries(request).filter(([name]) =>
    name !== "messages" && !known.includes(name)));
  return { ...fields, messages, extensions };
}

function assertInline(value: unknown): void {
  const pending = [value];
  while (pending.length) {
    const data = pending.pop();
    if (Array.isArray(data)) pending.push(...data);
    if (!isRecord(data)) continue;
    for (const [key, item] of Object.entries(data)) {
      if (externalFields.has(key) && item != null && !(Array.isArray(item) && item.length === 0)) {
        throw new Error("external or provider-managed state");
      }
      pending.push(item);
    }
  }
}

function atPointer(document: Json, pointer: string): [Json | unknown[], string | number] {
  if (!pointer.startsWith("/") || pointer.length > 256) throw new Error("unsupported slot pointer");
  const pieces = pointer.slice(1).split("/");
  let current: unknown = document;
  for (const [index, piece] of pieces.entries()) {
    const segment = piece.replace(/~1/gu, "/").replace(/~0/gu, "~");
    if (Array.isArray(current)) {
      if (!/^(0|[1-9][0-9]*)$/u.test(segment) || Number(segment) >= current.length) {
        throw new Error("missing array slot");
      }
      const key = Number(segment);
      if (index === pieces.length - 1) return [current, key];
      current = current[key];
    } else if (isRecord(current) && Object.hasOwn(current, segment)) {
      if (index === pieces.length - 1) return [current, segment];
      current = current[segment];
    } else {
      throw new Error("missing slot");
    }
  }
  throw new Error("missing slot");
}

function slot(owner: Json | unknown[], key: string | number): unknown {
  return Array.isArray(owner) ? owner[Number(key)] : owner[String(key)];
}

/** A bounded, local vault for approved TypeScript text-call observations and replay. */
export class ProviderReplayVault {
  readonly #key = randomBytes(32);
  readonly #issuer = randomUUID();
  readonly #records = new Map<string, { record: Snapshot; seal: string; bytes: number }>();
  readonly #ports = new Map<string, ReplayPort>();
  readonly #active = new Set<string>();
  readonly #revoked = new Set<string>();
  #bytes = 0;

  constructor(readonly now = (): number => Math.floor(Date.now() / 1000),
              readonly capacity = 128, readonly maxBytes = 8 * 1024 * 1024) {
    if (!Number.isSafeInteger(capacity) || capacity < 1 || capacity > 4096 ||
        !Number.isSafeInteger(maxBytes) || maxBytes < 65_536 || maxBytes > 67_108_864) {
      throw new Error("invalid vault limits");
    }
  }

  #sign(kind: string, data: unknown): string {
    return createHmac("sha256", this.#key).update(canonical([this.#issuer, kind, data])).digest("hex");
  }

  #verify(kind: string, seal: string, data: unknown): boolean {
    return /^[0-9a-f]{64}$/u.test(seal) &&
      timingSafeEqual(Buffer.from(seal, "hex"), Buffer.from(this.#sign(kind, data), "hex"));
  }

  /** Issue an operator grant scoped to one provider, run and subject. */
  authorize(subject: string, provider: string, runId: string, operations: Access[],
            sources: string[] = [], ttl = 300): ReplayGrant {
    if (![subject, provider, runId, ...sources].every(id) || !operations.length || sources.length > 128 ||
        operations.some((operation) => !["capture", "inspect", "replay", "approve"].includes(operation)) ||
        !Number.isSafeInteger(ttl) || ttl < 1 || ttl > 86_400) throw new Error("invalid grant");
    const claims = { subject, provider, runId, sources: [...sources], operations: [...operations],
      expiresAt: this.now() + ttl };
    return { ...claims, seal: this.#sign("grant", claims) };
  }

  /** Pin a trusted local replay port, without making a network request. */
  install(provider: string, port: ReplayPort): void {
    if (!id(provider) || this.#ports.has(provider)) throw new Error("provider identity is already pinned or invalid");
    this.#ports.set(provider, port);
  }

  /** Block future replay of a recorded source version or all versions. */
  revokeSource(source: string, version = "*"): void {
    this.#revoked.add(canonical([source, version]));
  }

  #access(grant: ReplayGrant, operation: Access, provider = grant.provider, runId = grant.runId): void {
    const { seal, ...claims } = grant;
    if (!this.#verify("grant", seal, claims) || grant.expiresAt <= this.now() ||
        !grant.operations.includes(operation) || grant.provider !== provider || grant.runId !== runId) {
      throw new Error("expired or unauthorized grant");
    }
  }

  #sources(grant: ReplayGrant, sources: ReplaySource[]): void {
    if (sources.length > 128 || sources.some((source) => !id(source.id) || !id(source.version) ||
        !/^[0-9a-f]{64}$/u.test(source.value_digest) || !Number.isSafeInteger(source.expires_at) ||
        source.expires_at <= this.now() || !grant.sources.includes(source.id) ||
        this.#revoked.has(canonical([source.id, source.version])) ||
        this.#revoked.has(canonical([source.id, "*"])))) {
      throw new Error("expired or unauthorized source");
    }
  }

  /** Compute the stable identity for one trusted observed invocation and attempt. */
  captureId(grant: ReplayGrant, invocationId: string, attempt = 1): string {
    return digest([grant.provider, grant.runId, invocationId, attempt]);
  }

  /** Capture the observed request around the application's explicit native port. */
  async capture(grant: ReplayGrant, intent: ReplayIntent, native: Json, invoke: ReplayPort): Promise<unknown> {
    this.#access(grant, "capture");
    const attempt = intent.attempt ?? 1;
    const ttl = intent.ttl ?? 300;
    const sources = copy(intent.sources ?? []);
    this.#sources(grant, sources);
    if (!id(intent.invocationId) || !Number.isSafeInteger(attempt) || attempt < 1 || attempt > 128 ||
        !Number.isSafeInteger(ttl) || ttl < 1 || ttl > 86_400 || (intent.editable?.length ?? 0) > 32) {
      throw new Error("invalid capture intent");
    }
    const identities = new Set(sources.map((source) => canonical([source.id, source.version, source.occurrence ?? 1])));
    if (identities.size !== sources.length || new Set(intent.editable).size !== (intent.editable?.length ?? 0)) {
      throw new Error("capture inputs contain ambiguous source or slot identities");
    }
    const captureId = this.captureId(grant, intent.invocationId, attempt);
    if (this.#active.has(captureId) || this.#records.has(captureId) || this.#active.size >= this.capacity) {
      throw new Error("duplicate or unadmitted invocation and attempt");
    }
    const record: Snapshot = {
      id: captureId, provider: grant.provider, runId: grant.runId, invocationId: intent.invocationId,
      attempt, expiresAt: this.now() + ttl, sources, fidelity: "opaque", evidenceComplete: false,
      status: "incomplete", blockers: [], slots: Object.create(null) as Record<string, string>,
    };
    const requestedModel = id(native.model);
    if (requestedModel) record.requestedModel = requestedModel;
    try {
      const detached = safe(native) as Json;
      record.fidelity = "incomplete";
      assertInline(detached);
      record.normalized = normalizeCapturedRequest(detached);
      for (const pointer of intent.editable ?? []) {
        const [owner, key] = atPointer(detached, pointer);
        record.slots[pointer] = digest(slot(owner, key));
      }
      record.native = detached;
      record.requestDigest = digest(detached);
      record.fidelity = "complete";
      record.evidenceComplete = intent.evidenceComplete === true;
    } catch {
      delete record.native;
      delete record.normalized;
      delete record.requestDigest;
      record.slots = {};
      record.blockers.push("private, opaque, unsupported, or incomplete input");
    }
    this.#active.add(captureId);
    try {
      const response = await invoke(native);
      const observedModel = isRecord(response) ? id(response.model) : undefined;
      if (observedModel) record.observedModel = observedModel;
      record.status = "complete";
      return response;
    } finally {
      this.#active.delete(captureId);
      if (record.status !== "complete") {
        record.fidelity = "incomplete";
        record.evidenceComplete = false;
        record.blockers.push("unconfirmed native call outcome");
        delete record.native;
        delete record.normalized;
        delete record.requestDigest;
        record.slots = {};
      }
      const bytes = Buffer.byteLength(canonical(record));
      while (this.#records.size && (this.#records.size >= this.capacity || this.#bytes + bytes > this.maxBytes)) {
        const oldest: string = this.#records.keys().next().value!;
        this.#bytes -= this.#records.get(oldest)!.bytes;
        this.#records.delete(oldest);
      }
      if (bytes <= this.maxBytes) {
        this.#records.set(captureId, { record, seal: this.#sign("capture", record), bytes });
        this.#bytes += bytes;
      }
    }
  }

  #read(captureId: string, grant: ReplayGrant, operation: Access): Snapshot {
    this.#access(grant, operation);
    const stored = this.#records.get(captureId);
    if (!stored || !this.#verify("capture", stored.seal, stored.record)) throw new Error("capture unavailable");
    this.#access(grant, operation, stored.record.provider, stored.record.runId);
    return stored.record;
  }

  /** Inspect permitted metadata without returning recoverable content. */
  inspect(captureId: string, grant: ReplayGrant): Json {
    const { native, normalized, sources, ...summary } = this.#read(captureId, grant, "inspect");
    return copy({ ...summary, sources: sources.filter((source) => grant.sources.includes(source.id)) });
  }

  /** Build exact or explicitly transformed text-call input from a captured snapshot. */
  prepare(captureId: string, grant: ReplayGrant, substitutions: ReplaySubstitution[] = []): ReplayPlan {
    const observed = this.#read(captureId, grant, "replay");
    this.#sources(grant, observed.sources);
    if (!observed.native || observed.fidelity !== "complete" || observed.expiresAt <= this.now() ||
        substitutions.length > 32 || digest(observed.native) !== observed.requestDigest) {
      throw new Error("complete unexpired observation required");
    }
    const native = copy(observed.native);
    const pointers: string[] = [];
    for (const edit of substitutions) {
      if (observed.slots[edit.pointer] !== edit.expected_digest ||
          pointers.some((prior) => prior === edit.pointer || prior.startsWith(edit.pointer + "/") ||
            edit.pointer.startsWith(prior + "/"))) throw new Error("unapproved, stale, or overlapping slot");
      pointers.push(edit.pointer);
      const [owner, key] = atPointer(native, edit.pointer);
      if (digest(slot(owner, key)) !== edit.expected_digest) throw new Error("original slot changed");
      if (Array.isArray(owner)) owner[Number(key)] = safe(edit.value);
      else Object.defineProperty(owner, key, { value: safe(edit.value), writable: true, enumerable: true,
                                               configurable: true });
    }
    const candidate = safe(native) as Json;
    assertInline(candidate);
    return { captureId, fidelity: substitutions.length ? "transformed" : "complete",
      native: candidate, normalized: normalizeCapturedRequest(candidate), substitutions: copy(substitutions),
      digest: digest([captureId, candidate, substitutions]) };
  }

  /** Sign explicit approval for the exact transformed plan. */
  approve(plan: ReplayPlan, reviewer: ReplayGrant): ReplayApproval {
    const record = this.#read(plan.captureId, reviewer, "approve");
    this.#sources(reviewer, record.sources);
    if (!plan.substitutions.length || plan.fidelity !== "transformed" || record.expiresAt <= this.now() ||
        plan.digest !== digest([plan.captureId, plan.native, plan.substitutions])) throw new Error("invalid candidate");
    const terms = { captureId: plan.captureId, planDigest: plan.digest, reviewer: reviewer.subject,
      expiresAt: Math.min(this.now() + 60, reviewer.expiresAt, record.expiresAt) };
    return { ...terms, seal: this.#sign("approval", terms) };
  }

  /** Invoke the pinned port once for an exact, or separately approved transformed, text request. */
  async execute(plan: ReplayPlan, grant: ReplayGrant, approval?: ReplayApproval): Promise<unknown> {
    const verified = this.prepare(plan.captureId, grant, plan.substitutions);
    if (canonical(verified) !== canonical(plan)) throw new Error("replay plan changed");
    if (verified.fidelity === "transformed") {
      if (!approval) throw new Error("separate approval required");
      const { seal, ...terms } = approval;
      if (terms.reviewer === grant.subject || terms.captureId !== plan.captureId ||
          terms.planDigest !== plan.digest || terms.expiresAt <= this.now() ||
          !this.#verify("approval", seal, terms)) throw new Error("separate matching approval required");
    }
    const tools = verified.native.tools;
    if (verified.native.stream === true || (tools != null && (!Array.isArray(tools) || tools.length)) ||
        ["functions", "response_format", "format"].some((key) => Object.hasOwn(verified.native, key))) {
      throw new Error("TypeScript replay supports text calls without tools or structured outputs");
    }
    const port = this.#ports.get(grant.provider);
    if (!port) throw new Error("trusted replay port is unavailable");
    const response = await port(copy(verified.native));
    return { status: "complete", requestDigest: digest(verified.native), fidelity: verified.fidelity,
      response, effects: [] };
  }
}
