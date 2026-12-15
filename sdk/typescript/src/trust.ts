import {createHash, createPublicKey, verify, type KeyObject} from "node:crypto";

const domains = {
  manifest: "ContextPlay\0manifest\0v2\0",
  platform: "ContextPlay\0platform\0v2\0",
  "distribution-ack": "ContextPlay\0distribution-ack\0v1\0",
} as const;

/** Operator-provisioned Ed25519 trust, with irreversible process-local retirement. */
export class SigningTrust {
  #epoch = 0;
  #keys = new Map<string, KeyObject>();
  #history = new Map<string, string>();

  constructor(epoch: number, keys: Readonly<Record<string, string>>) { this.rotate(epoch, keys); }

  /** Replace the complete allowlist. An empty object retires every key. */
  rotate(epoch: number, keys: Readonly<Record<string, string>>): void {
    if (!Number.isSafeInteger(epoch) || epoch <= this.#epoch) throw new Error("trust epoch must increase");
    if (!keys || typeof keys !== "object" || Array.isArray(keys)) throw new TypeError("invalid trust snapshot");
    const next = new Map<string, KeyObject>();
    const incoming = Object.entries(keys);
    const seen = new Set(this.#history.values());
    for (const [name, encoded] of incoming) {
      if (!/^[A-Za-z0-9_-]{1,64}$/.test(name)) throw new Error("invalid signing key identifier");
      const raw = Buffer.from(encoded, "base64");
      if (raw.length !== 32 || raw.toString("base64") !== encoded) throw new Error("invalid signing key encoding");
      if (this.#history.has(name)) {
        if (!this.#keys.has(name) || this.#history.get(name) !== encoded) throw new Error("retired or reassigned signing key");
      } else if (seen.has(encoded)) throw new Error("aliased signing key");
      next.set(name, createPublicKey({
        key: Buffer.concat([Buffer.from("302a300506032b6570032100", "hex"), raw]), format: "der", type: "spki",
      }));
      seen.add(encoded);
    }
    this.#keys = next;
    for (const [name, encoded] of incoming) this.#history.set(name, encoded);
    this.#epoch = epoch;
  }

  /** ASCII key IDs and Base64 values make this sorted shape canonical. */
  fingerprint(): string {
    const keys = [...this.#keys.keys()].sort().map(name => [name,this.#history.get(name)]);
    return createHash("sha256").update(JSON.stringify({epoch:this.#epoch, keys})).digest("hex");
  }

  active(name: unknown): boolean { return typeof name === "string" && this.#keys.has(name); }

  verify(name: unknown, epoch: unknown, purpose: keyof typeof domains, message: Buffer, signature: Buffer): void {
    const key = typeof name === "string" ? this.#keys.get(name) : undefined;
    if (!key) throw new Error("unknown or retired signing key");
    if (typeof epoch !== "number" || !Number.isSafeInteger(epoch) || epoch < 1 || epoch > this.#epoch) {
      throw new Error("invalid signing epoch");
    }
    if (!Object.hasOwn(domains,purpose)) throw new Error("invalid signature domain");
    const domain = Buffer.from(domains[purpose]);
    if (!verify(null, Buffer.concat([domain, message]), key, signature)) throw new Error("invalid signature");
  }
}
