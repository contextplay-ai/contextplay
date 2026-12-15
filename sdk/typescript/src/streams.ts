import {AsyncLocalStorage} from "node:async_hooks";
import {createHash, createHmac, randomUUID} from "node:crypto";
import {EventEmitter} from "node:events";
import {types} from "node:util";
import type {Delivery} from "./index.js";

export type StreamPolicy = Readonly<{sample_per_million: number; chunks_per_part: number}>;
export type StreamIdentity = Readonly<{run: string; invocation: string; attempt?: number; parents?: readonly string[]}>;
export type StreamEvent = Readonly<{
  protocol: "1.0"; id: string; run: string; invocation: string; attempt: number; seq: number;
  parents: readonly string[]; kind: "request" | "part" | "complete" | "failed" | "cancelled";
  boundary: "client"; fidelity: "opaque"; policy: string; artifact: null;
}>;

/** Synchronous provider notifications for one subscription. */
export type StreamPushHooks<T> = Readonly<{
  /** Offer a native chunk and return whether the source should continue. */
  next(value: T, seq: number, final: boolean): boolean;
  /** Signal normal exhaustion of the source. */
  end(): void;
  /** Signal a provider failure with its original thrown or rejected value. */
  error(original: unknown): void;
}>;

/** Result when a push subscription ends without throwing an error. */
export type StreamPushResult = "complete" | "incomplete" | "cancelled";

type PushFailure = {status: "failed" | "cancelled"; error: unknown};
type PushOutcome = {status: StreamPushResult} | PushFailure;

const maxSequence = 1_000_000_000;
const domExceptionName = Object.getOwnPropertyDescriptor(DOMException.prototype, "name")?.get;

function synchronousFunction(callback: unknown): boolean {
  return typeof callback === "function" && !types.isAsyncFunction(callback) && !types.isGeneratorFunction(callback);
}

function requireSynchronousResult(result: unknown, callback: string): void {
  if (types.isPromise(result)) {
    // Observe rejection from the invalid callback without waiting for it.
    void Promise.prototype.then.call(result, undefined, () => {});
  } else if (!types.isGeneratorObject(result)) {
    if (result === null || (typeof result !== "object" && typeof result !== "function") ||
        !("then" in result) || typeof result.then !== "function") return;
  }
  throw new TypeError(`stream ${callback} must be synchronous`);
}

function callbackFailure(error: unknown): PushFailure {
  if (typeof error === "object" && error !== null) {
    const nativeError = types.isNativeError(error);
    for (let value: object | null = error; value && !types.isProxy(value); value = Object.getPrototypeOf(value)) {
      const name = Object.getOwnPropertyDescriptor(value, "name");
      if (!name) continue;
      if (nativeError && name.value === "AbortError") return {status: "cancelled", error};
      if (value === DOMException.prototype && name.get === domExceptionName) {
        try {
          if (name.get?.call(error) === "AbortError") return {status: "cancelled", error};
        } catch {
          // An Error can borrow this prototype without being a DOMException.
        }
      }
      break;
    }
  }
  return {status: "failed", error};
}

function detachableHooks<T>(target: StreamPushHooks<T> | undefined) {
  const hooks: StreamPushHooks<T> = {
    next: (value, seq, final) => target?.next(value, seq, final) ?? false,
    end: () => target?.end(),
    error: (original) => target?.error(original),
  };
  return {hooks, detach: () => { target = undefined; }};
}

export function validTraceLabel(value: unknown): value is string {
  return typeof value === "string" && !value.startsWith("sk-") && !value.startsWith("AIza") &&
    /^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$/.test(value);
}

/** Protocol 1.0 stream metadata. Never read or serialize chunk contents. */
export class StreamObserver {
  readonly #key: Buffer;
  readonly #policy: StreamPolicy;
  readonly #digest: string;
  constructor(readonly delivery: Delivery<StreamEvent>, policy: StreamPolicy, key: Uint8Array) {
    const {chunks_per_part, sample_per_million} = policy;
    if (!(key instanceof Uint8Array) || key.length < 32 || Object.keys(policy).length !== 2 ||
        !Number.isInteger(chunks_per_part) || chunks_per_part < 1 || chunks_per_part > 4096 ||
        !Number.isInteger(sample_per_million) || sample_per_million < 0 || sample_per_million > 1_000_000) {
      throw new Error("invalid stream policy or sampling key");
    }
    this.#key = Buffer.from(key);
    this.#policy = {chunks_per_part, sample_per_million};
    this.#digest = createHash("sha256").update(JSON.stringify(this.#policy)).digest("hex");
  }

  sampled(run: string): boolean {
    if (!validTraceLabel(run)) throw new Error("invalid run identity");
    const draw = createHmac("sha256", this.#key).update(run).digest().readUInt32BE(0);
    return draw * 1_000_000 < this.#policy.sample_per_million * 2 ** 32;
  }

  #start(identity: StreamIdentity) {
    const {run, invocation, attempt = 1, parents: inputParents = []} = identity;
    if (!Array.isArray(inputParents) || inputParents.length > 128) throw new Error("invalid stream identity");
    const parents = Object.freeze([...inputParents]);
    if (!validTraceLabel(invocation) || !Number.isInteger(attempt) || attempt < 1 || attempt > maxSequence ||
        parents.length > 128 || !parents.every(validTraceLabel) || new Set(parents).size !== parents.length ||
        parents.includes(invocation)) throw new Error("invalid stream identity");
    const sampled = this.sampled(run);
    let seq = 0, pending = 0;
    const emit = (kind: StreamEvent["kind"]) => sampled && this.delivery.offer({
      protocol: "1.0", id: randomUUID(), run, invocation, attempt, seq: ++seq, parents, kind,
      boundary: "client", fidelity: "opaque", policy: this.#digest, artifact: null,
    });
    emit("request");
    return {
      chunk: () => {
        if (sampled && ++pending === this.#policy.chunks_per_part) {
          emit("part");
          pending = 0;
        }
      },
      finish: (terminal?: "complete" | "failed" | "cancelled") => {
        if (pending) emit("part");
        if (terminal) emit(terminal);
      },
    };
  }

  async *stream<T>(identity: StreamIdentity, source: AsyncIterable<T>): AsyncGenerator<T> {
    const trace = this.#start(identity);
    let terminal: StreamEvent["kind"] = "cancelled";
    let iterator: AsyncIterator<T> | undefined;
    let failed = false;
    try {
      iterator = source[Symbol.asyncIterator]();
      for (;;) {
        const step = await iterator.next();
        if (step.done) break;
        trace.chunk();
        yield step.value;
      }
      terminal = "complete";
    } catch (error) {
      failed = true;
      terminal = error instanceof Error && error.name === "AbortError" ? "cancelled" : "failed";
      throw error;
    } finally {
      try {
        if (terminal !== "complete") await iterator?.return?.();
      } catch (cleanupError) {
        if (!failed) throw cleanupError;
      } finally {
        trace.finish(terminal);
      }
    }
  }

  /** Observe one callback subscription and pass native chunks to a synchronous consumer. */
  async push<T>(
    identity: StreamIdentity,
    subscribe: (hooks: StreamPushHooks<T>, signal?: AbortSignal) => () => void,
    consume: (value: T) => boolean | void,
    signal?: AbortSignal,
  ): Promise<StreamPushResult> {
    if (!synchronousFunction(subscribe) || !synchronousFunction(consume)) {
      throw new TypeError("stream subscribe and consume must be synchronous functions");
    }
    const trace = this.#start(identity);
    const subscriberScope = AsyncLocalStorage.snapshot();
    // A fresh child scope also isolates enterWith() calls on older Node releases.
    const inSubscriberScope: typeof subscriberScope = (callback, ...args) =>
      subscriberScope(() => AsyncLocalStorage.snapshot()(callback, ...args));
    let outcome: PushOutcome | undefined;
    let notify!: (result: PushOutcome) => void;
    const finished = new Promise<PushOutcome>((resolve) => { notify = resolve; });
    const stop = (result: PushOutcome): void => {
      if (outcome) return;
      outcome = result;
      notify(result);
    };

    const abort = (): void => {
      if (signal?.aborted) stop({status: "cancelled", error: signal.reason});
    };
    let chunkCount = 0;
    let framed = true;
    let finalSeen = false;
    let consuming = false;
    let deferredEnd = false;
    const end = (): void => {
      abort();
      if (outcome) return;
      if (consuming) deferredEnd = true;
      else stop({status: framed && finalSeen ? "complete" : "incomplete"});
    };
    const {hooks, detach} = detachableHooks<T>({
      next(value, seq, final) {
        abort();
        if (outcome) return false;
        if (consuming) {
          stop({status: "failed", error: new Error("reentrant stream next")});
          return false;
        }
        chunkCount++;
        if (seq !== chunkCount || chunkCount > maxSequence || typeof final !== "boolean" || finalSeen) framed = false;
        if (final === true) finalSeen = true;
        consuming = true;
        try {
          trace.chunk();
          const continued = inSubscriberScope(consume, value);
          requireSynchronousResult(continued, "consumer");
          if (continued === false) stop({status: "cancelled"});
        } catch (error) {
          abort();
          if (!outcome) stop(callbackFailure(error));
        } finally {
          consuming = false;
        }
        if (deferredEnd) end();
        return !outcome;
      },
      end,
      error(original) {
        abort();
        if (!outcome && !deferredEnd) stop(callbackFailure(original));
      },
    });

    let detachAbort: (() => void) | undefined;
    let teardown: (() => void) | undefined;
    try {
      if (signal && !signal.aborted) {
        if (EventEmitter.addAbortListener) {
          const listener = EventEmitter.addAbortListener(signal, abort);
          detachAbort = () => listener[Symbol.dispose]();
        } else {
          signal.addEventListener("abort", abort);
          detachAbort = () => signal.removeEventListener("abort", abort);
        }
      }
      abort();
      if (!outcome) {
        const cleanup = inSubscriberScope(subscribe, hooks, signal);
        requireSynchronousResult(cleanup, "subscription");
        if (!synchronousFunction(cleanup)) {
          throw new TypeError("stream subscribe must return a synchronous teardown function");
        }
        teardown = cleanup;
      }
    } catch (error) {
      // Synchronous end remains provisional until subscribe returns a teardown.
      abort();
      if (!outcome || !("error" in outcome)) outcome = callbackFailure(error);
    }

    let result = outcome ?? await finished;
    let cleanupFailure: PushFailure | undefined;
    detach();
    try {
      if (teardown) requireSynchronousResult(inSubscriberScope(teardown), "teardown");
    } catch (error) {
      cleanupFailure = callbackFailure(error);
    } finally {
      detachAbort?.();
    }
    if (!("error" in result)) {
      if (signal?.aborted) result = {status: "cancelled", error: signal.reason};
      else if (cleanupFailure) result = cleanupFailure;
    }
    trace.finish(result.status === "incomplete" ? undefined : result.status);
    if ("error" in result) throw result.error;
    return result.status;
  }
}
