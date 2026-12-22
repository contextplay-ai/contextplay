import {SigningTrust} from "./trust.js";
/** Local verification and rendering for the generic ContextPlay registry. */
import { AsyncLocalStorage } from "node:async_hooks";
import { createHash, createPublicKey, verify, type KeyObject } from "node:crypto";
import { setTimeout as delay } from "node:timers/promises";
import { canonical, digest } from "./index.js";
import { renderSpaces, renderWord, renderWords } from "./render-unicode.js";

export type PlatformScope = Readonly<{
  tenant: string; project: string; workflow: string; environment: string;
  workflowDigest: string; cohortKey?: string | null;
}>;

type Obj = Record<string, unknown>;
type Attestation = {payload: Obj; signature: string};
type AssessmentKind = "resolve" | "experiments" | "optimize" | "reviews" | "revoke";
type VerifyOptions = {kinds?: readonly AssessmentKind[]; now?: number};
const hex = /^[0-9a-f]{64}$/;
const cursorPattern = /^(0|[1-9][0-9]{0,18})(?![\s\S])/;
const acknowledgementDomain = Buffer.from("ContextPlay\0distribution-ack\0v1\0");
const claims = ["format", "tenant", "project", "workflow", "kind", "actor", "issued_at", "expires_at", "record", "cohort_key"];

function object(value: unknown): value is Obj {
  return typeof value === "object" && value !== null && [Object.prototype, null].includes(Object.getPrototypeOf(value));
}

function record(value: unknown, label: string): Obj {
  if (!object(value)) throw new TypeError(`invalid ${label}`);
  return value;
}

function hashed(value: unknown): value is string { return typeof value === "string" && value.length === 64 && hex.test(value); }
function uint(value: unknown): value is number { return typeof value === "number" && Number.isSafeInteger(value) && value >= 0; }
function seconds(): number { return Date.now() / 1000; }

function standardBase64(value: unknown): Buffer {
  if (typeof value !== "string" || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(value)) {
    throw new TypeError("invalid standard base64");
  }
  const binary = Buffer.from(value, "base64");
  if (binary.toString("base64") !== value) throw new TypeError("noncanonical standard base64");
  return binary;
}

function publicKey(value: string | KeyObject): KeyObject {
  if (typeof value !== "string") return value;
  const key = standardBase64(value);
  if (key.length !== 32) throw new TypeError("invalid Ed25519 public key");
  return createPublicKey({
    key: Buffer.concat([Buffer.from("302a300506032b6570032100", "hex"), key]),
    format: "der", type: "spki",
  });
}

function envelope(value: unknown): Attestation {
  const wrapper = record(value, "attestation");
  const signed = record(Object.hasOwn(wrapper, "attestation") ? wrapper.attestation : wrapper, "attestation");
  if (Object.keys(signed).length !== 2 || !Object.hasOwn(signed,"signature") || typeof signed.signature !== "string") {
    throw new TypeError("invalid attestation envelope");
  }
  return {payload: record(signed.payload,"claims"), signature: signed.signature};
}

/** Validate the signed claims in a team response or an exported attestation. */
export function verifyPlatformAttestation(
  value: unknown, scope: PlatformScope, trustedKey: string | KeyObject | SigningTrust,
  {kinds = ["resolve"], now = seconds()}: VerifyOptions = {},
): Obj {
  const signed = envelope(value);
  const fields = trustedKey instanceof SigningTrust ? [...claims, "key_id", "epoch"] : claims;
  if (Object.keys(signed.payload).length !== fields.length || !fields.every(key => Object.hasOwn(signed.payload,key))) {
    throw new TypeError("invalid attestation claims");
  }
  const verifiedBytes = canonical(signed.payload);
  const payload = record(JSON.parse(verifiedBytes),"claims");
  if (trustedKey instanceof SigningTrust) {
    trustedKey.verify(payload.key_id, payload.epoch, "platform", Buffer.from(verifiedBytes), standardBase64(signed.signature));
  } else if (!verify(null, Buffer.from(verifiedBytes), publicKey(trustedKey), standardBase64(signed.signature))) {
    throw new TypeError("invalid attestation signature");
  }
  if (payload.format !== (trustedKey instanceof SigningTrust ? 2 : 1) || payload.tenant !== scope.tenant || payload.project !== scope.project
    || payload.workflow !== scope.workflow || !kinds.includes(payload.kind as AssessmentKind)
    || typeof payload.actor !== "string" || !payload.actor.trim()) {
    throw new TypeError("attestation scope or kind mismatch");
  }
  if (!uint(payload.issued_at) || !uint(payload.expires_at) || !(payload.issued_at <= now && now < payload.expires_at)) {
    throw new TypeError("attestation lease is inactive");
  }
  const result = record(payload.record,"signed record");
  switch (payload.kind) {
    case "resolve": {
      if (result.environment !== scope.environment || result.workflow_digest !== scope.workflowDigest
        || payload.cohort_key !== (scope.cohortKey ?? null)) {
        throw new TypeError("pin workflow, environment, or cohort mismatch");
      }
      if (!uint(result.generation) || !hashed(result.version) || !object(result.context)
        || !Object.hasOwn(result,"evidence") || (result.evidence !== null && !hashed(result.evidence))
        || typeof result.canary !== "boolean" || (result.canary && scope.cohortKey == null)
        || typeof result.pin_id !== "string" || !result.pin_id
        || !hashed(result.policy_digest) || !hashed(result.worker_digest)
        || !uint(result.issued_at) || !uint(result.expires_at) || result.issued_at > payload.issued_at
        || payload.expires_at > result.expires_at) {
        throw new TypeError("invalid signed pin");
      }
      break;
    }
    case "experiments":
    case "optimize": {
      const claim = record(result.claim,"evidence claim");
      if (result.digest !== digest(claim) || claim.workflow_digest !== scope.workflowDigest
        || !["candidate","baseline","dataset","holdout","worker_digest","policy_digest"].every(field => hashed(claim[field]))
        || !uint(claim.expires_at) || payload.expires_at > claim.expires_at) {
        throw new TypeError("invalid signed evaluation evidence");
      }
      break;
    }
    case "reviews": {
      if (result.environment !== scope.environment || result.workflow_digest !== scope.workflowDigest || result.reviewer !== payload.actor
        || (result.decision !== "approve" && result.decision !== "reject") || !uint(result.expected_generation)
        || (result.decision === "approve" && (
          !["version","evidence","policy_digest","worker_digest"].every(field => hashed(result[field]))
          || !uint(result.expires_at) || payload.expires_at > result.expires_at
        ))) {
        throw new TypeError("invalid signed review");
      }
      break;
    }
    case "revoke": {
      const state = record(result.state,"revocation state");
      if (result.environment !== scope.environment || result.workflow_digest !== scope.workflowDigest
        || !hashed(result.version) || !uint(result.generation) || result.actor !== payload.actor
        || state.generation !== result.generation || state.id !== scope.environment) {
        throw new TypeError("invalid signed revocation");
      }
      break;
    }
    default: throw new TypeError("unsupported attestation kind");
  }
  return payload;
}

const verifiedPin = Symbol("verified platform pin");
// Retain the issuing authority for direct renders as well as nested run helpers.
const validateRender = new WeakMap<PlatformPin, (now?: number) => void>();

/** JSON exported from a verified local lease retains the original signature. */
export class PlatformPin {
  #document: string;
  constructor(proof: typeof verifiedPin, signed: Attestation, readonly version: string, readonly generation: number, readonly expiresAt: number) {
    if (proof !== verifiedPin) throw new TypeError("verified pin required");
    this.#document = canonical(signed);
    Object.freeze(this);
  }
  export(): Attestation { return JSON.parse(this.#document) as Attestation; }
  get context(): Obj { return record(record(this.export().payload.record,"pin").context,"context"); }
}

/** Run scope with local request assembly and per-inference lease validation. */
export type PlatformRun = Readonly<{
  pin: PlatformPin;
  render: (manifest: unknown, agent: string, call: string, inputs: PlatformInputs, now?: number) => PlatformRequest;
}>;

/** In-process cache and nested run scope for one trusted workflow and cohort. */
export class PlatformAuthority {
  readonly scope: PlatformScope;
  readonly #key: KeyObject | SigningTrust;
  readonly #revoked = new Set<string>();
  readonly #active = new AsyncLocalStorage<PlatformPin>();
  #pin?: PlatformPin;
  #minimumGeneration = 0;
  #pending?: Promise<PlatformPin>;
  #monitor?: Promise<PlatformPin | undefined>;
  #cursor = "0";
  #recheckReview = false;
  #erased = false;

  constructor(scope: PlatformScope, trustedKey: string | SigningTrust) {
    if (![scope.tenant, scope.project, scope.workflow, scope.environment].every(key => typeof key === "string" && key)
      || !hashed(scope.workflowDigest) || (scope.cohortKey != null && (
        typeof scope.cohortKey !== "string" || !scope.cohortKey.trim() || Buffer.byteLength(scope.cohortKey) > 256
      ))) {
      throw new TypeError("invalid platform scope");
    }
    this.scope = Object.freeze({...scope});
    this.#key = trustedKey instanceof SigningTrust ? trustedKey : publicKey(trustedKey);
  }

  #activeSigner(pin: PlatformPin): boolean {
    return !(this.#key instanceof SigningTrust) || this.#key.active(pin.export().payload.key_id);
  }

  #check(pin: PlatformPin, now = seconds()): void {
    if (!this.#activeSigner(pin)) throw new Error("retired signing key");
    if (this.#erased) throw new Error("the workflow was erased");
    if (this.#revoked.has(pin.version)) throw new Error("the pinned version is revoked");
    if (!Number.isFinite(now) || pin.expiresAt <= now) throw new Error("the pin lease expired or clock is invalid");
    if (now < (pin.export().payload.issued_at as number)) throw new Error("pin issued in the future");
  }

  /** Verify a forwarded pin without replacing the cache for new runs. */
  accept(value: unknown, now?: number): PlatformPin {
    const signed = envelope(value);
    const payload = verifyPlatformAttestation(signed,this.scope,this.#key,{now});
    const selected = record(payload.record,"pin");
    const pin = new PlatformPin(verifiedPin,{payload,signature:signed.signature},
      selected.version as string, selected.generation as number, payload.expires_at as number);
    this.#check(pin,now);
    validateRender.set(pin, at => this.#check(pin,at));
    return pin;
  }

  /** Install the most recent valid envelope for this cohort. */
  install(value: unknown, now?: number): PlatformPin {
    return this.#install(value,now,false);
  }

  #install(value: unknown, now: number | undefined, authoritative: boolean): PlatformPin {
    const pinned = this.accept(value,now);
    if (pinned.generation < this.#minimumGeneration) throw new Error("release generation precedes an invalidation");
    if (this.#recheckReview && !authoritative) throw new Error("the cached release requires authenticated revalidation");
    const prev = this.#pin;
    if (prev) {
      const old = prev.export().payload;
      const next = pinned.export().payload;
      if ((old.epoch as number) > (next.epoch as number)) throw new Error("signing epoch regressed");
      const before = record(old.record,"pin");
      const after = record(pinned.export().payload.record,"pin");
      const stable = ["version","workflow_digest","context","canary","evidence","policy_digest","worker_digest"];
      const same = pinned.generation === prev.generation;
      const freshRecheck = authoritative && this.#recheckReview;
      if (same && freshRecheck && ((after.issued_at as number) < (before.issued_at as number)
        || after.pin_id === before.pin_id)) {
        throw new Error("revalidation returned an older or reused release lease");
      }
      const demotion = freshRecheck && before.canary === true && after.canary === false
        && ["workflow_digest","policy_digest","worker_digest"].every(key => before[key] === after[key]);
      if (pinned.generation < prev.generation || (same
        && stable.some(key => canonical(before[key] ?? null) !== canonical(after[key] ?? null)) && !demotion)) {
        throw new Error("release generation regressed or was reused");
      }
      if (same && prev.expiresAt > pinned.expiresAt && !freshRecheck
        && old.key_id === next.key_id && old.epoch === next.epoch) return prev;
    }
    this.#pin = pinned;
    if (authoritative) this.#recheckReview = false;
    return pinned;
  }

  /** Coalesce concurrent refresh calls issued outside inference. */
  refreshFrom(fetch: () => Promise<unknown>): Promise<PlatformPin> {
    if (!this.#pending) {
      this.#pending = Promise.resolve().then(fetch).then(value => this.install(value))
        .finally(() => { this.#pending = undefined; });
    }
    return this.#pending;
  }

  /** Apply a signed revocation to future and currently pinned local runs. */
  observeRevocation(value: unknown, now?: number): string {
    const payload = verifyPlatformAttestation(value,this.scope,this.#key,{kinds:["revoke"],now});
    const revocation = record(payload.record,"revocation");
    const version = revocation.version as string;
    this.#revoked.add(version);
    this.#minimumGeneration = Math.max(this.#minimumGeneration,revocation.generation as number);
    return version;
  }

  /** Choose a verified pin from memory. */
  resolve(now?: number): PlatformPin {
    if (this.#erased) throw new Error("the workflow was erased");
    if (!this.#pin) throw new Error("no verified release lease is cached");
    this.#check(this.#pin,now);
    if (this.#pin.generation < this.#minimumGeneration) throw new Error("release generation precedes an invalidation");
    if (this.#recheckReview) throw new Error("the cached release requires authenticated revalidation");
    return this.#pin;
  }

  /** Verify the compact acknowledgement for the current installed lease.
   * The optional caller transport receives only the proof and cannot replace the lease. */
  async acknowledge(
    proof: unknown,
    send?: (body: Readonly<{acknowledgement: Attestation}>) => Promise<unknown>,
    now?: number,
  ): Promise<{acknowledgement: Attestation}> {
    const installed = this.resolve(now);
    const claims = installed.export().payload;
    const pin = record(claims.record,"pin");
    const signed = record(proof,"distribution acknowledgement");
    const encoded = signed.signature;
    if (Object.keys(signed).length !== 2 || !Object.hasOwn(signed,"payload")
      || !Object.hasOwn(signed,"signature") || typeof encoded !== "string") {
      throw new TypeError("invalid distribution acknowledgement envelope");
    }
    const expected = {
      format:"contextplay-distribution-ack-v1", tenant:claims.tenant, project:claims.project,
      workflow:claims.workflow, actor:claims.actor, environment:pin.environment, generation:pin.generation,
      pin_id:pin.pin_id, issued_at:claims.issued_at, expires_at:claims.expires_at,
      key_id:claims.key_id ?? null, epoch:claims.epoch ?? null,
    };
    const message = canonical(expected);
    if (canonical(signed.payload) !== message) throw new TypeError("distribution acknowledgement does not match current pin");
    const bytes = Buffer.from(message);
    const signature = standardBase64(encoded);
    if (this.#key instanceof SigningTrust) {
      this.#key.verify(expected.key_id,expected.epoch,"distribution-ack",bytes,signature);
    } else if (!verify(null,Buffer.concat([acknowledgementDomain,bytes]),this.#key,signature)) {
      throw new TypeError("invalid distribution acknowledgement signature");
    }
    if (this.resolve(now) !== installed) throw new Error("installed pin changed before acknowledgement");
    const body = {acknowledgement:{payload:expected,signature:encoded}};
    if (send) await send(structuredClone(body));
    return body;
  }

  #snapshot(): Obj {
    if (!(this.#key instanceof SigningTrust)) throw new Error("named signing trust required for snapshots");
    return {kind:"platform-lease-v1", trust:this.#key.fingerprint(), pin:this.resolve().export(),
      cursor:this.#cursor, revoked:[...this.#revoked].sort()};
  }

  /** Persist a usable lease off-path. Keep the digest in independent trusted storage. */
  async saveSnapshot(path: string, key: string): Promise<string> {
    const {writeSnapshot} = await import("./snapshot.js");
    const value = this.#snapshot();
    const receipt = await writeSnapshot(path,key,value);
    if (canonical(this.#snapshot()) !== canonical(value)) throw new Error("release state changed while writing snapshot");
    return receipt;
  }

  /** Start a fresh authority only after verifying the cached signature, scope and live trust. */
  static async fromSnapshot(scope: PlatformScope, trust: SigningTrust, path: string, key: string,
                            expectedDigest: string,
                            fetchNotices: (cursor: string) => Promise<unknown>): Promise<PlatformAuthority> {
    const {readSnapshot} = await import("./snapshot.js");
    const value = await readSnapshot(path,key,expectedDigest);
    const {kind,cursor,revoked} = value;
    if (Object.keys(value).length !== 5 || kind !== "platform-lease-v1" || value.trust !== trust.fingerprint()
      || typeof cursor !== "string" || !cursorPattern.test(cursor) || BigInt(cursor) > 9223372036854775807n
      || !Array.isArray(revoked) || !revoked.every(hashed)) {
      throw new Error("invalid release snapshot or changed signing trust");
    }
    const authority = new PlatformAuthority(scope,trust);
    authority.#cursor = cursor;
    for (const version of revoked) authority.#revoked.add(version);
    authority.install(value.pin);
    await authority.syncInvalidations(fetchNotices,async () => {
      throw new Error("release snapshot requires a fresh lease");
    },{renewWithin:0});
    authority.resolve();
    if (value.trust !== trust.fingerprint()) throw new Error("signing trust changed during restore");
    return authority;
  }

  /** Checkpoint for the last fully processed invalidation page. */
  get invalidationCursor(): string { return this.#cursor; }

  #consumePage(value: unknown, previous: string): boolean {
    const page = record(value,"invalidation page");
    if (!Array.isArray(page.items) || page.items.length > 100 || typeof page.more !== "boolean") throw new TypeError("invalid invalidation page");
    let last = previous;
    const events = page.items.map(raw => {
      const notice = record(raw,"invalidation");
      if (notice.workflow !== this.scope.workflow) throw new TypeError("invalid invalidation workflow");
      if (typeof notice.cursor !== "string" || !cursorPattern.test(notice.cursor)
        || BigInt(notice.cursor) <= BigInt(last) || BigInt(notice.cursor) > 9223372036854775807n) {
        throw new TypeError("invalidation cursor is not monotonically ordered");
      }
      last = notice.cursor;
      const {kind,environment,generation} = notice;
      if (kind === "erase") {
        if (environment !== null || generation !== null) throw new TypeError("invalid erasure notice");
      } else if (!["revoke","transitions","telemetry","reviews"].includes(kind as string)
        || typeof environment !== "string" || !environment || !uint(generation)) {
        throw new TypeError("invalid workflow invalidation");
      }
      let revoked: string | undefined;
      if (kind === "revoke") {
        const signed = verifyPlatformAttestation(notice,{...this.scope,environment:environment as string},this.#key,{kinds:["revoke"]});
        const revoke = record(signed.record,"revocation");
        if (revoke.generation !== generation) throw new TypeError("notice and signed generation differ");
        if (environment === this.scope.environment) revoked = revoke.version as string;
      }
      return {kind,environment,generation:generation as number,revoked};
    });
    if (page.next_cursor !== last || (page.more && events.length === 0)) {
      throw new TypeError("invalidation page did not advance correctly");
    }
    for (const {kind,environment,generation,revoked} of events) {
      if (kind === "erase") {
        this.#erased = true;
        this.#pin = undefined;
      } else if (revoked !== undefined) {
        this.#revoked.add(revoked);
        this.#minimumGeneration = Math.max(this.#minimumGeneration,generation);
      } else if ((kind === "transitions" || kind === "telemetry") && environment === this.scope.environment) {
        this.#minimumGeneration = Math.max(this.#minimumGeneration,generation);
      } else {
        const current = this.#pin;
        const canAffectCanary = !current || record(current.export().payload.record,"pin").canary === true;
        const sameEnvironmentReview = kind === "reviews" && environment === this.scope.environment
          && (!current || generation >= current.generation);
        if ((environment === "staging" && canAffectCanary)
          || (sameEnvironmentReview && (canAffectCanary || this.scope.environment === "staging"))) {
          this.#recheckReview = true;
        }
      }
    }
    this.#cursor = last;
    return page.more;
  }

  /** Poll authenticated notices and renew an expiring or invalidated lease. */
  syncInvalidations(
    fetchNotices: (cursor: string) => Promise<unknown>, fetchPin: () => Promise<unknown>,
    {renewWithin = 30}: {renewWithin?: number} = {},
  ): Promise<PlatformPin | undefined> {
    if (!Number.isFinite(renewWithin) || renewWithin < 0) throw new TypeError("renewWithin must be nonnegative");
    if (!this.#monitor) {
      const synchronize = async () => {
        if (this.#erased) return undefined;
        let complete = false;
        for (let pages = 0; pages < 10; pages++) {
          const cursor = this.#cursor;
          const more = this.#consumePage(await fetchNotices(cursor),cursor);
          if (this.#erased) return undefined;
          if (!more) { complete = true; break; }
        }
        if (!complete) throw new Error("invalidation backlog remains after ten pages");
        if (this.#erased) return undefined;
        const pin = this.#pin;
        if (!pin || !this.#activeSigner(pin) || this.#revoked.has(pin.version) || pin.generation < this.#minimumGeneration
          || this.#recheckReview || pin.expiresAt - seconds() <= renewWithin) {
          return this.#install(await fetchPin(),undefined,true);
        }
        return this.resolve();
      };
      this.#monitor = Promise.resolve().then(synchronize).finally(() => { this.#monitor = undefined; });
    }
    return this.#monitor;
  }

  /** Run an opt-in background loop until the AbortSignal fires or the workflow is erased. */
  async watch(
    fetchNotices: (cursor: string) => Promise<unknown>, fetchPin: () => Promise<unknown>,
    {signal, intervalMs = 5000, renewWithin = 30, onError}: {
      signal: AbortSignal; intervalMs?: number; renewWithin?: number; onError?: (error: unknown) => void;
    },
  ): Promise<void> {
    if (!Number.isFinite(intervalMs) || intervalMs <= 0) throw new TypeError("intervalMs must be positive");
    if (!Number.isFinite(renewWithin) || renewWithin < 0) throw new TypeError("renewWithin must be nonnegative");
    while (!signal.aborted) {
      try {
        if (await this.syncInvalidations(fetchNotices,fetchPin,{renewWithin}) === undefined) return;
      } catch (error) {
        if (!signal.aborted) onError?.(error);
      }
      if (signal.aborted) break;
      try { await delay(intervalMs,undefined,{signal}); }
      catch (error) { if (!signal.aborted) throw error; }
    }
  }

  /** Keep the exact selected lease across nested asynchronous work. */
  run<T>(callback: (run: PlatformRun) => T, options: {envelope?: unknown; now?: number} = {}): T {
    const parent = this.#active.getStore();
    const forwarded = options.envelope === undefined ? undefined : this.accept(options.envelope,options.now);
    if (parent && forwarded && canonical(parent.export()) !== canonical(forwarded.export())) {
      throw new Error("nested run pin differs from its parent");
    }
    const pin = parent ?? forwarded ?? this.resolve(options.now);
    this.#check(pin,options.now);
    return this.#active.run(pin,() => callback(Object.freeze({
      pin,
      render: (manifest: unknown, agent: string, call: string, inputs: PlatformInputs, now?: number) => {
        return renderPlatformRequest(manifest,pin,agent,call,inputs,now);
      },
    })));
  }
}

export type PlatformInputs = Readonly<{entry: Obj; upstream?: Obj; internal?: Obj}>;
export type PlatformRequest = Readonly<{
  normalized: Obj; transport: Obj; provenance: Obj; sources: Obj; estimatedTokens: number;
}>;

const dimensionNames = ["system_prompt","user_prompt","few_shot","rag","memory","tools","history","model","upstream","output_schema","context_window"];
const optionalDimensions = ["rag","memory","history","few_shot"];
const templatePattern = /\{\{([^{}]*)\}\}/gu;
type MessageGroup = {dimension: string; key: string; messages: Obj[]; source: Obj};
const maxExpansion = 4 * 1024 * 1024;
const maxParts = 32768;
const nativeMedia = new Set(["image","image_url","input_image","file","input_file","audio","input_audio","video","video_url"]);
const mediaSignatures = new Map([["image/png",Buffer.from("89504e470d0a1a0a","hex")],
  ["application/pdf",Buffer.from("%PDF-")]]);

/** A stable rejection from the resolved registered renderer. */
export class PlatformRenderError extends TypeError {
  constructor(readonly code: "INVALID_INPUT" | "SOURCE_MISSING" | "INVALID_TEMPLATE" | "INVALID_HISTORY" |
    "CONTEXT_LIMIT" | "INVALID_MEDIA" | "PROVIDER_UNSUPPORTED", message: string) { super(message); }
}

function requireSize(size: number): void {
  if (size > maxExpansion) throw new PlatformRenderError("CONTEXT_LIMIT","rendered context exceeds the expansion limit");
}

function text(value: unknown, label: string): string {
  if (typeof value !== "string") throw new TypeError(`invalid ${label}`);
  return value;
}
function list(value: unknown, label: string): unknown[] {
  if (!Array.isArray(value)) throw new TypeError(`invalid ${label}`);
  return value;
}
function numeric(value: unknown, min: number, max: number, integer = false): number {
  if (typeof value !== "number" || !Number.isFinite(value) || value < min || value > max
    || (integer && !Number.isSafeInteger(value))) throw new TypeError("invalid model or retrieval setting");
  return value;
}
function canonicalText(value: unknown): string { return typeof value === "string" ? value : canonical(value); }

function substitute(value: unknown, sources: Obj, reads: Obj[]): unknown {
  let expanded = 0;
  const charge = (item: string) => {
    expanded += Buffer.byteLength(item);
    requireSize(expanded);
  };
  const resolve = (pointer: string): unknown => {
    let current: unknown = sources;
    const path = pointer.split(".");
    for (const segment of path) {
      if (!object(current) || !Object.hasOwn(current,segment)) {
        throw new PlatformRenderError("SOURCE_MISSING",`template source '${pointer}' is unavailable`);
      }
      current = current[segment];
    }
    const origin = path[0] === "upstream" && path.length > 1
      ? record(sources.upstream_origins,"origins")[path[1]] || path[0] : path[0];
    reads.push({source:pointer,digest:digest(current),origin,substituted:origin === "explicit_substitution"});
    return current;
  };
  const walk = (item: unknown): unknown => {
    if (Array.isArray(item)) return item.map(walk);
    if (object(item)) return Object.fromEntries(Object.keys(item).sort().map(key => [key,walk(item[key])]));
    if (typeof item !== "string") return item;
    const slots = [];
    for (const match of item.matchAll(templatePattern)) {
      const pointer = match[1].replace(renderSpaces, "");
      const valid = pointer.split(".").every(segment => /^[A-Za-z]/u.test(segment) &&
        [...segment.slice(1)].every(character => character === "-" || renderWord(character)));
      if (valid) slots.push({start:match.index,end:match.index + match[0].length,pointer});
    }
    if (slots.length === 1 && slots[0].start === 0 && slots[0].end === item.length) {
      const result = resolve(slots[0].pointer);
      charge(canonicalText(result));
      return result;
    }
    let cursor = 0;
    const literals = slots.map(({start,end}) => {
      const literal = item.slice(cursor,start);
      cursor = end;
      return literal;
    });
    literals.push(item.slice(cursor));
    const remainder = literals.join("");
    if (remainder.includes("{{") || remainder.includes("}}")) {
      throw new PlatformRenderError("INVALID_TEMPLATE","malformed template expression");
    }
    charge(remainder);
    const result = slots.map(({pointer}, index) => {
      const rendered = canonicalText(resolve(pointer));
      charge(rendered);
      return literals[index] + rendered;
    });
    result.push(literals[literals.length-1]);
    return result.join("");
  };
  return walk(value);
}

function historyError(): PlatformRenderError {
  return new PlatformRenderError("INVALID_HISTORY","history messages and tool responses must be well formed and paired");
}

function* historyGroups(history: unknown[], sources: Obj, reads: Obj[]): Generator<MessageGroup> {
  const seen = new Set<string>();
  const waiting = new Set<string>();
  let messages: Obj[] = [];
  let key = "";
  const turns: MessageGroup[] = [];
  for (const [index,raw] of history.entries()) {
    const fields = ["role","content","name","tool_call_id","tool_calls"];
    if (!object(raw) || Object.keys(raw).length !== fields.length || fields.some(field => !Object.hasOwn(raw,field)) ||
        (raw.name !== null && typeof raw.name !== "string") ||
        (typeof raw.content !== "string" && !Array.isArray(raw.content))) throw historyError();
    const item = Object.fromEntries(Object.entries(raw).filter(([,value]) => value !== null));
    const role = item.role;
    const calls = item.tool_calls;
    const response = item.tool_call_id;
    if ((calls !== undefined && (role !== "assistant" || !Array.isArray(calls) || calls.length > 32)) ||
        (response !== undefined && role !== "tool")) throw historyError();
    if (role === "tool") {
      if (typeof response !== "string" || !waiting.delete(response)) throw historyError();
    } else {
      if (waiting.size || !["user","assistant","system"].includes(role as string)) throw historyError();
      key = String(index);
      for (const call of (calls ?? []) as unknown[]) {
        if (!object(call) || typeof call.id !== "string" || !call.id.replace(renderSpaces, "") || seen.has(call.id)) throw historyError();
        seen.add(call.id);
        waiting.add(call.id);
      }
    }
    messages.push(item);
    if (!waiting.size) {
      turns.push({dimension:"history",key,messages,source:{}});
      messages = [];
    }
  }
  if (waiting.size) throw historyError();
  for (const turn of turns) {
    let bytes = 1;
    for (const item of turn.messages) {
      item.content = substitute(item.content,sources,reads);
      bytes += 1 + Buffer.byteLength(canonical(item));
      requireSize(bytes);
    }
    yield turn;
  }
}

function verifyMedia(part: Obj): void {
  const fail = () => new PlatformRenderError("INVALID_MEDIA","fixture media must match its bounded verified descriptor");
  const fields = ["type","media_type","data","sha256","revision","transform"];
  const signature = typeof part.media_type === "string" ? mediaSignatures.get(part.media_type) : undefined;
  const {data, revision, sha256, transform} = part;
  if (Object.keys(part).length !== fields.length || fields.some(key => !Object.hasOwn(part,key)) || !signature ||
      typeof data !== "string" || data.length < 1 || data.length > 43692 ||
      typeof revision !== "string" || !revision.replace(renderSpaces, "") || [...revision].length > 128 || !hashed(sha256) || transform !== "identity") {
    throw fail();
  }
  let binary: Buffer;
  try { binary = standardBase64(data); } catch { throw fail(); }
  if (binary.length < 1 || binary.length > 32768 || !binary.subarray(0,signature.length).equals(signature) ||
      createHash("sha256").update(binary).digest("hex") !== sha256) throw fail();
}

function contentParts(content: unknown, provider: Obj): unknown[] {
  if (typeof content === "string") return [content];
  if (!Array.isArray(content) || !content.length || !content.every(object)) throw historyError();
  for (const part of content) {
    if (part.type === "text" && typeof part.text !== "string") throw historyError();
    if (part.type === "fixture_media") verifyMedia(part);
    if (typeof part.type === "string" && nativeMedia.has(part.type)) {
      throw new PlatformRenderError("PROVIDER_UNSUPPORTED","native media is outside the registered fixture boundary");
    }
  }
  if (provider.provider === "ollama") throw new PlatformRenderError("PROVIDER_UNSUPPORTED","Ollama requires text messages");
  return content;
}

function defaultContext(value: unknown, override: unknown): Obj {
  const context = {...record(value,"call context"),...record(override,"context overrides")};
  if (Object.keys(context).some(key => !dimensionNames.includes(key))) throw new TypeError("unknown context dimension");
  const rag = {query:"",top_k:0,min_score:0,chunks:[],...record(context.rag ?? {},"retrieval")};
  const window = {max_tokens:16384,truncate:"drop",drop_order:optionalDimensions,...record(context.context_window ?? {},"context window")};
  const model = {temperature:0,top_p:1,seed:0,max_output_tokens:128,...record(context.model,"model selection")};
  const history = list(context.history ?? [],"history").map(entry => ({
    name:null,tool_call_id:null,tool_calls:null,...record(entry,"history entry"),
  }));
  const system = text(context.system_prompt ?? "","system prompt");
  const user = text(context.user_prompt,"user prompt");
  const id = text(record(model,"selection").id,"model id");
  return {
    system_prompt:system,user_prompt:user,few_shot:list(context.few_shot ?? [],"examples"),
    rag:{...rag,query:text(rag.query,"retrieval query"),top_k:numeric(rag.top_k,0,32,true),
      min_score:numeric(rag.min_score,0,Number.MAX_SAFE_INTEGER,true),chunks:list(rag.chunks,"chunks")},
    memory:list(context.memory ?? [],"memory"),tools:list(context.tools ?? [],"tools"),history,
    model:{id,temperature:numeric(model.temperature,0,2),top_p:numeric(model.top_p,Number.MIN_VALUE,1),
      seed:numeric(model.seed,0,2**31-1,true),max_output_tokens:numeric(model.max_output_tokens,1,4096,true)},
    upstream:record(context.upstream ?? {},"upstream overrides"),output_schema:context.output_schema ?? null,
    context_window:{...window,max_tokens:numeric(window.max_tokens,128,131072,true),
      truncate:text(window.truncate,"truncation"),drop_order:list(window.drop_order,"drop order")},
  };
}

function fixed(value: unknown, keys: readonly string[]): Obj {
  const result = record(value,"normalized renderer object");
  if (Object.keys(result).length !== keys.length || keys.some(key => !Object.hasOwn(result,key))) {
    throw new TypeError("unexpected renderer fields");
  }
  return result;
}

function checkResolved(context: Obj): void {
  const identifier = (value: unknown) => typeof value === "string" && /^[A-Za-z][A-Za-z0-9_-]{0,63}(?![\s\S])/u.test(value);
  const length = (value: unknown, max: number, min = 0) => {
    const size = [...text(value,"registered text")].length;
    if (size < min || size > max) throw new TypeError("invalid registered text length");
  };
  const array = (value: unknown, max: number) => {
    const items = list(value,"registered items");
    if (items.length > max) throw new TypeError("too many registered items");
    return items;
  };
  const unique = (items: Obj[], name: string) => {
    const values = items.map(item => item[name]);
    if (!values.every(identifier) || new Set(values).size !== values.length) throw new TypeError("invalid registered identities");
  };
  const schema = (value: unknown) => {
    const pending = [record(value,"registered schema") as unknown];
    while (pending.length) {
      const item = pending.pop();
      if (Array.isArray(item)) {
        for (const child of item) pending.push(child);
      } else if (object(item)) {
        if (["$ref","$dynamicRef","$recursiveRef"].some(key => Object.hasOwn(item,key))) {
          throw new TypeError("external schema reference");
        }
        for (const child of Object.values(item)) pending.push(child);
      }
    }
  };
  length(context.system_prompt,24000);
  length(context.user_prompt,24000);
  for (const value of array(context.few_shot,32)) {
    const example = fixed(value,["user","assistant"]);
    text(example.user,"example user");
    text(example.assistant,"example assistant");
  }
  const rag = fixed(context.rag,["query","top_k","chunks","min_score"]);
  const chunks = array(rag.chunks,256).map(chunk => fixed(chunk,["id","document","version","text"]));
  unique(chunks,"id");
  for (const chunk of chunks) {
    if (!identifier(chunk.document)) throw new TypeError("invalid document identity");
    length(chunk.version,128,1);
    length(chunk.text,24000);
  }
  const memory = array(context.memory,32).map(item => fixed(item,["key","version","text"]));
  unique(memory,"key");
  for (const item of memory) {
    length(item.version,128,1);
    length(item.text,24000);
  }
  const tools = array(context.tools,32).map(tool => fixed(tool,["name","description","parameters"]));
  unique(tools,"name");
  for (const tool of tools) {
    text(tool.description,"tool description");
    schema(tool.parameters);
  }
  array(context.history,128);
  if (!identifier(record(context.model,"model").id)) throw new TypeError("invalid model ID");
  if (context.output_schema !== null) schema(context.output_schema);
  const window = fixed(context.context_window,["max_tokens","drop_order","truncate"]);
  if ((window.truncate !== "drop" && window.truncate !== "reject") ||
      array(window.drop_order,4).some(item => !optionalDimensions.includes(item as string))) {
    throw new TypeError("invalid context window");
  }
}

const schemaKeywords = new Set([
  "$schema","$id","$comment","$defs","title","description","default","examples","readOnly","writeOnly",
  "deprecated","format","contentEncoding","contentMediaType","contentSchema",
  "type","const","enum","anyOf","allOf","oneOf","not","if","then","else",
  "minProperties","maxProperties","required","properties","patternProperties","additionalProperties","propertyNames",
  "dependentRequired","dependentSchemas","minItems","maxItems","items","prefixItems","contains","minContains","maxContains","uniqueItems",
  "minLength","maxLength","pattern","minimum","maximum","exclusiveMinimum","exclusiveMaximum","multipleOf",
]);

function schemaMatches(schema: unknown, value: unknown): boolean {
  if (typeof schema === "boolean") return schema;
  const s = record(schema,"JSON Schema");
  if (Object.keys(s).some(key => !schemaKeywords.has(key))) throw new TypeError("unsupported local JSON Schema keyword");
  if (s.type !== undefined) {
    const types = Array.isArray(s.type) ? s.type : [s.type];
    const accepted = types.some(type => {
      switch (type) {
        case "object": return object(value);
        case "array": return Array.isArray(value);
        case "null": return value === null;
        case "integer": return Number.isInteger(value);
        case "string": case "boolean": case "number": return typeof value === type;
        default: throw new TypeError("invalid JSON Schema type");
      }
    });
    if (!accepted) return false;
  }
  if (Object.hasOwn(s,"const") && canonical(s.const) !== canonical(value)) return false;
  if (s.enum !== undefined && !list(s.enum,"enum").some(item => canonical(item) === canonical(value))) return false;
  if (s.allOf !== undefined && !list(s.allOf,"allOf").every(item => schemaMatches(item,value))) return false;
  if (s.anyOf !== undefined && !list(s.anyOf,"anyOf").some(item => schemaMatches(item,value))) return false;
  if (s.oneOf !== undefined && list(s.oneOf,"oneOf").filter(item => schemaMatches(item,value)).length !== 1) return false;
  if (s.not !== undefined && schemaMatches(s.not,value)) return false;
  if (s.if !== undefined) {
    const selected = schemaMatches(s.if,value) ? s.then : s.else;
    if (selected !== undefined && !schemaMatches(selected,value)) return false;
  }

  const outside = (size: number, min: unknown, max: unknown) =>
    (typeof min === "number" && size < min) || (typeof max === "number" && size > max);
  if (object(value)) {
    const keys = Object.keys(value);
    if (outside(keys.length,s.minProperties,s.maxProperties)) return false;
    if (s.required !== undefined && !list(s.required,"required").every(key => Object.hasOwn(value,text(key,"property name")))) return false;
    const properties = record(s.properties ?? {},"properties");
    const patterns = Object.entries(record(s.patternProperties ?? {},"pattern properties"))
      .map(([pattern,rule]) => [new RegExp(pattern,"u"),rule] as const);
    for (const key of keys) {
      if (s.propertyNames !== undefined && !schemaMatches(s.propertyNames,key)) return false;
      const named = Object.hasOwn(properties,key);
      if (named && !schemaMatches(properties[key],value[key])) return false;
      const matching = patterns.filter(([pattern]) => pattern.test(key));
      if (matching.some(([,rule]) => !schemaMatches(rule,value[key]))) return false;
      if (!named && matching.length === 0 && s.additionalProperties !== undefined
        && !schemaMatches(s.additionalProperties,value[key])) return false;
    }
    for (const [name, dependencies] of Object.entries(record(s.dependentRequired ?? {},"dependent required"))) {
      if (Object.hasOwn(value,name) && !list(dependencies,"dependent required fields").every(key =>
        Object.hasOwn(value,text(key,"dependent field")))) return false;
    }
    for (const [name, rule] of Object.entries(record(s.dependentSchemas ?? {},"dependent schemas"))) {
      if (Object.hasOwn(value,name) && !schemaMatches(rule,value)) return false;
    }
  }
  if (Array.isArray(value)) {
    if (outside(value.length,s.minItems,s.maxItems)) return false;
    if (s.uniqueItems === true && new Set(value.map(canonical)).size !== value.length) return false;
    const prefix = list(s.prefixItems ?? [],"prefix items");
    if (!value.every((item,index) => {
      const rule = index < prefix.length ? prefix[index] : s.items;
      return rule === undefined || schemaMatches(rule,item);
    })) return false;
    if (s.contains !== undefined && outside(value.filter(item => schemaMatches(s.contains,item)).length,s.minContains ?? 1,s.maxContains)) {
      return false;
    }
  }
  if (typeof value === "string") {
    if (outside([...value].length,s.minLength,s.maxLength)) return false;
    if (typeof s.pattern === "string" && !new RegExp(s.pattern,"u").test(value)) return false;
  }
  if (typeof value === "number") {
    if (outside(value,s.minimum,s.maximum)) return false;
    if ((typeof s.exclusiveMinimum === "number" && value <= s.exclusiveMinimum)
      || (typeof s.exclusiveMaximum === "number" && value >= s.exclusiveMaximum)) return false;
    if (typeof s.multipleOf === "number" && !Number.isInteger(value/s.multipleOf)) return false;
  }
  return true;
}

/** Assemble one model request from a verified pin and a compatible local manifest. */
export function renderPlatformRequest(
  manifest: unknown, pin: PlatformPin, agentId: string, callId: string, inputs: PlatformInputs, now?: number,
): PlatformRequest {
  const validate = validateRender.get(pin);
  if (!validate) throw new TypeError("verified pin required");
  validate(now);
  const attestation = pin.export().payload;
  const selectedPin = record(attestation.record,"pin");
  if (digest(manifest) !== selectedPin.workflow_digest) throw new TypeError("workflow manifest does not match the pin");
  const schema = record(JSON.parse(canonical(manifest)),"workflow manifest");
  if (schema.id !== attestation.workflow) throw new TypeError("workflow identity does not match the pin");
  const boundary = record(JSON.parse(canonical(inputs)),"request inputs");
  const entry = record(boundary.entry,"entry");
  if (!schemaMatches(schema.entry_schema,entry)) throw new TypeError("entry does not match the registered schema");
  const agents = list(schema.agents,"agents").map(item => record(item,"agent"));
  const agent = agents.find(item => item.id === agentId);
  if (!agent) throw new TypeError("unknown agent");
  const calls = list(agent.calls,"calls").map(item => record(item,"call"));
  const index = calls.findIndex(item => item.id === callId);
  if (index < 0) throw new TypeError("unknown call");
  const call = calls[index];
  const edits = record(pin.context[agentId] ?? {},"agent overrides");
  const context = defaultContext(call.context,edits[callId] ?? {});
  const upstream = record(boundary.upstream ?? {},"upstream inputs");
  const overrides = record(context.upstream,"upstream overrides");
  const dependencies = list(agent.depends_on ?? [],"agent dependencies");
  const trusted = {...upstream,...overrides};
  for (const [name, value] of [...Object.entries(upstream),...Object.entries(overrides)]) {
    const source = agents.find(item => item.id === name);
    if (!dependencies.includes(name) || !source || !schemaMatches(source.output_schema ?? {},value)) {
      throw new TypeError("unregistered or invalid upstream input");
    }
  }
  const internal = record(boundary.internal ?? {},"internal");
  const permitted = calls.slice(0,index+1).map(item => item.id);
  if (Object.keys(internal).some(name => !permitted.includes(name))) throw new TypeError("unregistered internal input");
  const origins = Object.fromEntries(Object.keys(trusted).map(key => [
    key,Object.hasOwn(overrides,key) ? "explicit_substitution" : "graph_output",
  ]));
  const sources = {entry,upstream:trusted,internal,upstream_origins:origins};
  const selection = record(context.model,"model selection");
  const model = text(selection.id,"model ID");
  const provider = record(record(schema.models,"registered models")[model],"registered provider");
  return renderResolvedRequest(context,provider,(call.tool_choice ?? "auto") as "auto" | "none",sources);
}

/** Render resolved context from approved inputs. The caller supplies authorization and pinning. */
export function renderResolvedRequest(
  context: unknown, provider: unknown, toolChoice: "none" | "auto", sources: unknown,
): PlatformRequest {
  try {
    const original = fixed(context,dimensionNames);
    const checked = defaultContext({...original,history:[]},{});
    checked.history = original.history;
    if (canonical(checked) !== canonical(original)) throw new TypeError("context is not normalized");
    checkResolved(checked);
    const model = record(provider,"registered provider");
    if (typeof model.provider === "string" && model.provider !== "offline" && model.provider !== "ollama") {
      throw new PlatformRenderError("PROVIDER_UNSUPPORTED","unregistered provider");
    }
    if (typeof model.provider !== "string" || typeof model.name !== "string" ||
        !model.name.length || [...model.name].length > 128 ||
        (model.style !== undefined && !["standard", "compact", "detailed"].includes(model.style as string)) ||
        Object.keys(model).some(key => !["provider","name","style"].includes(key)) ||
        (model.provider === "ollama" && (!/^[a-zA-Z0-9][a-zA-Z0-9._-]*:[a-zA-Z0-9][a-zA-Z0-9._-]*$/.test(model.name) ||
          model.name.toLowerCase().includes("cloud"))) || (toolChoice !== "none" && toolChoice !== "auto")) {
      throw new TypeError("invalid resolved provider or tool choice");
    }
    const fields = ["entry","upstream","internal","upstream_origins"];
    const approved = fixed(sources,fields);
    for (const name of fields) record(approved[name],name);
    if (Object.values(record(approved.upstream_origins,"origins")).some(origin => typeof origin !== "string")) {
      throw new TypeError("invalid origins");
    }
    canonical(approved);
    return renderResolved(checked,model,toolChoice,approved);
  } catch (error) {
    if (error instanceof PlatformRenderError) throw error;
    throw new PlatformRenderError("INVALID_INPUT","invalid resolved request inputs");
  }
}

function renderResolved(context: Obj, provider: Obj, toolChoice: "none" | "auto", sources: Obj): PlatformRequest {
  const reads: Obj[] = [];
  const groups: MessageGroup[] = [];
  let expanded = 0;
  let partCount = 0;
  const add = (group: MessageGroup) => {
    for (const item of group.messages) partCount += contentParts(item.content,provider).length;
    if (partCount > maxParts) throw new PlatformRenderError("CONTEXT_LIMIT","rendered context contains too many content items");
    expanded += Buffer.byteLength(canonical(group.messages));
    requireSize(expanded);
    groups.push(group);
  };
  const message = (dimension: string, key: string, role: string, value: unknown) => {
    add({dimension,key,messages:[{role,content:canonicalText(substitute(value,sources,reads))}],source:{}});
  };
  if (context.system_prompt) message("system_prompt","system","system",context.system_prompt);
  for (const [index, raw] of list(context.few_shot,"examples").entries()) {
    const example = record(raw,"example");
    add({dimension:"few_shot",key:String(index),source:{},messages:[
      {role:"user",content:canonicalText(substitute(example.user,sources,reads))},
      {role:"assistant",content:canonicalText(substitute(example.assistant,sources,reads))},
    ]});
  }

  const rag = record(context.rag,"retrieval");
  const query = canonicalText(substitute(rag.query,sources,reads));
  const queryWords = new Set(renderWords(query));
  const ranked = list(rag.chunks,"chunks").map(raw => {
    const chunk = record(raw,"chunk");
    const id = text(chunk.id,"chunk ID");
    const body = text(chunk.text,"chunk text");
    const intersect = new Set(renderWords(body).filter(word => queryWords.has(word)));
    return {id,body,score:intersect.size,document:text(chunk.document,"document"),version:chunk.version};
  }).sort((left,right) => (right.score-left.score) || (left.id < right.id ? -1 : left.id === right.id ? 0 : 1));
  const retrieval = ranked.map((chunk,index) => {
    const source = {document:chunk.document,version:chunk.version,rank:index+1,score:chunk.score,digest:digest(chunk.body)};
    const selected = index < (rag.top_k as number) && chunk.score >= (rag.min_score as number);
    if (selected) add({dimension:"rag",key:chunk.id,source,messages:[
      {role:"user",content:`Retrieved evidence (${chunk.document}/${chunk.id}): ${chunk.body}`},
    ]});
    return {id:chunk.id,selected,...source};
  });

  for (const raw of list(context.memory,"memory")) {
    const memory = record(raw,"memory item");
    const key = text(memory.key,"memory key");
    const body = text(memory.text,"memory text");
    add({dimension:"memory",key,source:{version:memory.version,digest:digest(body)},
      messages:[{role:"user",content:`Memory (${key}): ${body}`}]});
  }
  for (const group of historyGroups(list(context.history,"history"),sources,reads)) add(group);
  message("user_prompt","user","user",context.user_prompt);
  const originalGroups = groups.slice();

  const selection = record(context.model,"model selection");
  const tools = list(context.tools,"tool definitions").map(tool => ({type:"function",function:tool}));
  const window = record(context.context_window,"context window");
  const reserved = selection.max_output_tokens as number;
  const limit = window.max_tokens as number;
  const normalized: Obj = {model:selection,provider:provider.provider,requested_model:provider.name,
    tools,tool_choice:toolChoice,output_schema:context.output_schema};
  const transport: Obj = {model:provider.name,stream:false,options:{
    temperature:selection.temperature,top_p:selection.top_p,seed:selection.seed,num_predict:reserved,num_ctx:limit,
  }};
  if (tools.length && toolChoice === "auto") transport.tools = tools;
  if (context.output_schema !== null) transport.format = context.output_schema;
  const dropped: Obj[] = [];
  const order = list(window.drop_order,"drop order");
  let dropIndex = 0;
  let messages: Obj[];
  let estimatedTokens: number;
  for (;;) {
    messages = groups.flatMap(group => group.messages);
    normalized.messages = messages;
    transport.messages = messages;
    estimatedTokens = Buffer.byteLength(canonical(transport));
    if (estimatedTokens + reserved <= limit) break;
    const dimension = order[dropIndex];
    if (window.truncate === "reject" || dimension === undefined) {
      throw new PlatformRenderError("CONTEXT_LIMIT","required material exceeds context window");
    }
    const indices = groups.flatMap((group,index) => group.dimension === dimension ? [index] : []);
    if (indices.length === 0) { dropIndex++; continue; }
    const [removed] = groups.splice(dimension === "rag" ? indices[indices.length-1] : indices[0],1);
    const rendered = digest(removed.messages);
    dropped.push({dimension:removed.dimension,key:removed.key,digest:rendered,rendered_digest:rendered,
      reason:"context_window",...removed.source});
  }
  let cursor = 0;
  const counts: Record<string, number> = {};
  const starts = new Map<MessageGroup, number>();
  const retained = groups.map(group => {
    const rendered = digest(group.messages);
    starts.set(group,cursor);
    const positions = group.messages.map(() => cursor++);
    counts[group.dimension] = (counts[group.dimension] ?? 0) + 1;
    return {dimension:group.dimension,key:group.key,messages:positions,digest:rendered,rendered_digest:rendered,...group.source};
  });
  const dimensions = Object.fromEntries(Object.entries(context).map(([key,value]) => [key,digest(value)]));
  const parts = originalGroups.flatMap(group => {
    const start = starts.get(group);
    const selected = start !== undefined;
    return group.messages.flatMap((message,offset) => {
      const content = typeof message.content === "string" ? [message.content] : message.content as Obj[];
      return content.map((part,index) => {
        const media = object(part) && part.type === "fixture_media" ? part : undefined;
        return {dimension:group.dimension,key:group.key,message:start === undefined ? null : start+offset,
          offset,role:message.role,part:index,revision:media?.revision ?? dimensions[group.dimension],digest:digest(part),
          estimated_tokens:Buffer.byteLength(canonical(part)),selected,reason:selected ? "included" : "context_window",
          transform:media?.transform ?? "registered-v1"};
      });
    });
  });
  const requestDigest = digest(transport);
  const provenance = {
    boundary:provider.provider === "offline" ? "offline_model" : "ollama_chat",fidelity:"complete",
    evidence:"bounded_registered_inputs",request_digest:requestDigest,reads,retained,dropped,parts,upstream:sources.upstream_origins,
    retrieval:{query,candidates:retrieval},token_budget:{
      estimator:"canonical_utf8_bytes",estimated_input:estimatedTokens,reserved_output:reserved,limit,
    },dimensions,
  };
  const derived = {...sources,context:{
    messages,request_digest:requestDigest,system_prompt:messages.find(message => message.role === "system")?.content ?? "",
    user_prompt:messages[messages.length-1].content,model:provider.name,style:provider.style ?? "standard",
    temperature:selection.temperature,seed:selection.seed,retrieved:groups.filter(group => group.dimension === "rag")
      .flatMap(group => group.messages.map(message => message.content)),
    memory:groups.filter(group => group.dimension === "memory").flatMap(group => group.messages.map(message => message.content)),counts,
  }};
  return {normalized,transport,provenance,sources:derived,estimatedTokens};
}
