/** Authenticated asynchronous transport for the bounded local planner and renderer. */
import {createHmac, randomBytes, timingSafeEqual} from "node:crypto";
import {lstatSync, realpathSync} from "node:fs";
import {createConnection, type Socket} from "node:net";
import {dirname, isAbsolute} from "node:path";
import {
  decodeDecision, encodeDecisionDocument, invalidDecision, maxDocumentBytes, PlannerUnavailable, type Decision,
} from "./planner.js";
import {
  decodeRenderReport, encodeRenderDocument, invalidRender, maxRenderReportBytes, type RenderReport,
} from "./renderer.js";

const tagBytes = 32;
const maxSocketPath = process.platform === "linux" ? 107 : 103;

class Reader {
  readonly #chunks: AsyncIterableIterator<Buffer>;
  #remaining: Buffer = Buffer.alloc(0);

  constructor(socket: Socket) {
    // net connections remain in binary mode.
    this.#chunks = socket[Symbol.asyncIterator]() as AsyncIterableIterator<Buffer>;
  }

  async exact(size: number): Promise<Buffer> {
    const result = Buffer.allocUnsafe(size);
    let offset = 0;
    while (offset < size) {
      if (this.#remaining.length === 0) {
        const chunk = await this.#chunks.next();
        if (chunk.done) throw new Error("truncated sidecar frame");
        this.#remaining = chunk.value;
      }
      const used = Math.min(this.#remaining.length, size - offset);
      this.#remaining.copy(result, offset, 0, used);
      this.#remaining = this.#remaining.subarray(used);
      offset += used;
    }
    return result;
  }

  async expectEnd(): Promise<void> {
    if (this.#remaining.length > 0 || !(await this.#chunks.next()).done) {
      throw new Error("trailing sidecar response");
    }
  }
}

/** Use one authenticated Unix socket connection per planning or rendering call. */
export class Sidecar {
  readonly #path: string;
  readonly #key: Buffer;
  readonly #timeout: number;

  constructor(path: string, key: Uint8Array, timeoutMs = 5000) {
    if (typeof path !== "string" || !isAbsolute(path) || path.includes("\0") || Buffer.byteLength(path) > maxSocketPath) {
      throw new TypeError("the sidecar needs a valid absolute socket path");
    }
    if (!(key instanceof Uint8Array) || key.byteLength !== tagBytes) throw new TypeError("the sidecar key needs 32 bytes");
    if (!Number.isFinite(timeoutMs) || timeoutMs <= 0 || timeoutMs > 0x7fff_ffff) {
      throw new TypeError("the sidecar timeout must be positive and fit a timer");
    }
    this.#path = path;
    this.#key = Buffer.from(key);
    this.#timeout = timeoutMs;
  }

  /** Request one isolated replay decision without launching a fallback process. */
  async plan(document: unknown, signal?: AbortSignal): Promise<Decision> {
    const deadline = performance.now() + this.#timeout;
    signal?.throwIfAborted();
    const input = encodeDecisionDocument(document);
    if (input === undefined) return invalidDecision();
    const response = await this.#exchange(1, input, maxDocumentBytes + 1024, deadline, signal);
    let output: string;
    try {
      output = new TextDecoder("utf-8", {fatal: true, ignoreBOM: true}).decode(response);
    } catch {
      throw new PlannerUnavailable("invalid sidecar decision encoding");
    }
    const result = decodeDecision(output);
    this.#checkDeadline(deadline, signal);
    return result;
  }

  /** Render resolved inputs and independently validate the host's response. */
  async render(document: unknown, signal?: AbortSignal): Promise<RenderReport> {
    const deadline = performance.now() + this.#timeout;
    signal?.throwIfAborted();
    const input = encodeRenderDocument(document);
    if (input === undefined) return invalidRender();
    const response = await this.#exchange(2, input, maxRenderReportBytes, deadline, signal);
    const result = decodeRenderReport(input, response);
    this.#checkDeadline(deadline, signal);
    return result;
  }

  #checkDeadline(deadline: number, signal?: AbortSignal): void {
    signal?.throwIfAborted();
    if (performance.now() >= deadline) throw new PlannerUnavailable("trusted sidecar deadline elapsed");
  }

  #checkPath(): void {
    const uid = process.geteuid?.();
    const parent = lstatSync(dirname(this.#path));
    const socket = lstatSync(this.#path);
    if (uid === undefined || realpathSync(this.#path) !== this.#path
      || parent.uid !== uid || !parent.isDirectory() || (parent.mode & 0o7777) !== 0o700
      || socket.uid !== uid || !socket.isSocket() || (socket.mode & 0o7777) !== 0o600) {
      throw new Error("sidecar socket permissions or ownership are unsafe");
    }
  }

  #mac(...parts: Uint8Array[]): Buffer {
    const signer = createHmac("sha256", this.#key);
    for (const part of parts) signer.update(part);
    return signer.digest();
  }

  async #exchange(
    op: number, document: Uint8Array, maximum: number, deadline: number, signal?: AbortSignal,
  ): Promise<Buffer> {
    const failure = new PlannerUnavailable("trusted sidecar unavailable or incompatible");
    let socket: Socket | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const stop = () => { socket?.destroy(failure); };
    try {
      // Snapshot caller-owned bytes before waiting on the challenge.
      const input = Buffer.from(document);
      this.#checkPath();
      signal?.throwIfAborted();
      const remaining = deadline - performance.now();
      if (remaining <= 0) throw failure;
      socket = createConnection({path: this.#path, allowHalfOpen: true});
      const reader = new Reader(socket);
      signal?.addEventListener("abort", stop, {once: true});
      timer = setTimeout(stop, remaining);

      const hello = Buffer.concat([Buffer.from("CP01"), Buffer.of(op), randomBytes(tagBytes)]);
      socket.write(hello);
      const challenge = await reader.exact(2 * tagBytes);
      const nonce = challenge.subarray(0, tagBytes);
      if (!timingSafeEqual(challenge.subarray(tagBytes), this.#mac(Buffer.from("server"), hello, nonce))) {
        throw failure;
      }
      const size = Buffer.alloc(4);
      size.writeUInt32BE(input.length);
      const requestMac = this.#mac(Buffer.from("request"), hello, nonce, size, input);
      this.#checkDeadline(deadline, signal);
      socket.end(Buffer.concat([size, input, requestMac]));

      const header = await reader.exact(4);
      const length = header.readUInt32BE();
      if (length > maximum) throw failure;
      const output = await reader.exact(length);
      const tag = await reader.exact(tagBytes);
      if (!timingSafeEqual(tag, this.#mac(Buffer.from("response"), hello, nonce, requestMac, header, output))) {
        throw failure;
      }
      await reader.expectEnd();
      this.#checkDeadline(deadline, signal);
      return output;
    } catch {
      signal?.throwIfAborted();
      throw failure;
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener("abort", stop);
      socket?.destroy();
    }
  }
}
