/** Versioned, provider-free Rust rendering over resolved and authorized inputs. */
import {spawnSync} from "node:child_process";
import {isAbsolute} from "node:path";
import {canonical} from "./index.js";
import {renderResolvedRequest} from "./platform.js";
import {maxDocumentBytes, PlannerUnavailable} from "./planner.js";

const format = "contextplay-render-v1";
/** @internal Shared local renderer result limit. */
export const maxRenderReportBytes = 16 * 1024 * 1024;
const errors = new Set(["INVALID_INPUT", "SOURCE_MISSING", "INVALID_TEMPLATE", "INVALID_HISTORY",
  "CONTEXT_LIMIT", "INVALID_MEDIA", "PROVIDER_UNSUPPORTED"]);
type Fields = Record<string, unknown>;
export type RenderReport =
  | {format: typeof format; ok: false; code: string}
  | {format: typeof format; ok: true; normalized: Fields; transport: Fields; provenance: Fields};

function record(value: unknown): value is Fields {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** Use an absolute executable path or the render export from a trusted Node-API add-on. */
export function renderRegisteredSync(
  document: unknown, host: string | ((payload: Buffer) => Buffer), timeoutMs = 5000,
): RenderReport {
  if (typeof host !== "function" && !isAbsolute(host)) throw new TypeError("absolute renderer path required");
  const input = encodeRenderDocument(document);
  if (input === undefined) return invalidRender();
  let bytes: Buffer;
  try {
    if (typeof host === "function") bytes = host(input);
    else {
      const result = spawnSync(host, ["--render"], {input, env:{}, stdio:["pipe","pipe","ignore"],
        timeout:timeoutMs, maxBuffer:maxRenderReportBytes+1});
      if (result.error || result.status !== 0) throw new Error();
      bytes = result.stdout.at(-1) === 10 ? result.stdout.subarray(0,-1) : result.stdout;
    }
  } catch { throw new PlannerUnavailable("trusted renderer unavailable"); }
  return decodeRenderReport(input,bytes);
}

/** @internal Construct the existing local invalid-document report. */
export function invalidRender(): RenderReport {
  return {format,ok:false,code:"INVALID_INPUT"};
}

/** @internal Encode an input for either local renderer transport. */
export function encodeRenderDocument(document: unknown): Buffer | undefined {
  try {
    const input = document instanceof Uint8Array ? Buffer.from(document) : Buffer.from(canonical(document));
    return input.length <= maxDocumentBytes ? input : undefined;
  } catch {
    return undefined;
  }
}

/** @internal Apply the same canonical and reconstructed checks for both transports. */
export function decodeRenderReport(input: Buffer, bytes: Buffer): RenderReport {
  const failure = new PlannerUnavailable("incompatible renderer response");
  if (!Buffer.isBuffer(bytes) || bytes.length > maxRenderReportBytes) throw failure;
  try {
    const result: unknown = JSON.parse(bytes.toString("utf8"));
    if (!record(result) || result.format !== format || !Buffer.from(canonical(result)).equals(bytes)) throw failure;
    if (result.ok === false && Object.keys(result).length === 3 &&
        typeof result.code === "string" && errors.has(result.code)) return {format,ok:false,code:result.code};
    if (result.ok === true) {
      // Require complete host agreement, including dropped parts and template reads.
      const source = JSON.parse(input.toString("utf8"));
      if (source.format !== format) throw failure;
      const {normalized,transport,provenance} = renderResolvedRequest(
        source.context,source.provider,source.tool_choice,source.sources);
      const expected = {format,ok:true as const,normalized,transport,provenance};
      if (canonical(result) === canonical(expected)) return {format,ok:true,normalized,transport,provenance};
    }
  } catch { throw failure; }
  throw failure;
}
