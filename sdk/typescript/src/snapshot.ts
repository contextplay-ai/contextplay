/** Opt-in, authenticated local storage for already-verified release snapshots. */

import { createCipheriv, createDecipheriv, createHash, randomBytes, timingSafeEqual } from "node:crypto";
import { constants } from "node:fs";
import { mkdir, open, rename, unlink, type FileHandle } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { canonical } from "./index.js";

const MAGIC = Buffer.from("CPSNAP\x01", "ascii");
const AAD = Buffer.from("contextplay.release-snapshot.v1", "ascii");
const NONCE_BYTES = 12;
const TAG_BYTES = 16;
const OVERHEAD = MAGIC.length + NONCE_BYTES + TAG_BYTES;
const MAX_PLAINTEXT = 4 * 1024 * 1024;
const MAX_WIRE = OVERHEAD + MAX_PLAINTEXT;

function secret(key: string): Buffer {
  if (typeof key !== "string" || key.length !== 44 || !/^[A-Za-z0-9+/]{43}=$/.test(key)) {
    throw new Error("Snapshot key must be 32 bytes in canonical standard Base64");
  }
  const binary = Buffer.from(key, "base64");
  if (binary.toString("base64") !== key) {
    throw new Error("Snapshot key must be 32 bytes in canonical standard Base64");
  }
  return binary;
}

function payload(value: unknown): Buffer {
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("Snapshot payload must be a JSON object");
  }
  return Buffer.from(canonical(value), "utf8");
}

function errorCode(error: unknown): string | undefined {
  return (error as NodeJS.ErrnoException | null)?.code;
}

async function directory(path: string, create: boolean): Promise<FileHandle> {
  if (create) {
    try {
      await mkdir(path, {mode: 0o700});
    } catch (error) {
      if (errorCode(error) !== "EEXIST") throw error;
    }
  }
  const handle = await open(path, constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW);
  try {
    const info = await handle.stat();
    if (info.uid !== process.getuid?.() || (info.mode & 0o7777) !== 0o700) {
      throw new Error("Snapshot directory must be owned by the current user with mode 0700");
    }
    return handle;
  } catch (error) {
    await handle.close();
    throw error;
  }
}

async function boundedRead(path: string): Promise<Buffer> {
  const handle = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const info = await handle.stat();
    if (!info.isFile() || info.uid !== process.getuid?.() || (info.mode & 0o7777) !== 0o600) {
      throw new Error("Snapshot must be a regular owner-only file with mode 0600");
    }
    if (info.size <= OVERHEAD || info.size > MAX_WIRE) {
      throw new Error("Snapshot size exceeds its format limits");
    }
    const bytes = Buffer.alloc(info.size + 1);
    let total = 0;
    while (total < bytes.length) {
      const {bytesRead} = await handle.read(bytes, total, bytes.length - total, null);
      if (!bytesRead) break;
      total += bytesRead;
    }
    if (total !== info.size) throw new Error("Snapshot size changed while reading");
    return bytes.subarray(0, total);
  } finally {
    await handle.close();
  }
}

/** Atomically store an encrypted JSON object and return its file's SHA-256 digest. */
export async function writeSnapshot(path: string, key: string, value: Record<string, unknown>): Promise<string> {
  const encryptionKey = secret(key);
  const plaintext = payload(value);
  if (plaintext.length > MAX_PLAINTEXT) throw new Error("Snapshot payload exceeds 4 MiB");
  const nonce = randomBytes(NONCE_BYTES);
  const cipher = createCipheriv("aes-256-gcm", encryptionKey, nonce, {authTagLength: TAG_BYTES});
  cipher.setAAD(AAD);
  const wire = Buffer.concat([MAGIC, nonce, cipher.update(plaintext), cipher.final(), cipher.getAuthTag()]);
  const target = resolve(path);
  const parent = dirname(target);
  const dir = await directory(parent, true);
  try {
    const temporary = join(parent, ".contextplay-snapshot-" + randomBytes(16).toString("hex"));
    const file = await open(temporary, "wx", 0o600);
    let renamed = false;
    try {
      try {
        await file.chmod(0o600);
        await file.writeFile(wire);
        await file.sync();
      } finally {
        await file.close();
      }
      await rename(temporary, target);
      renamed = true;
      await dir.sync();
      const ancestor = await open(dirname(parent), constants.O_RDONLY | constants.O_DIRECTORY);
      try {
        await ancestor.sync();
      } finally {
        await ancestor.close();
      }
    } finally {
      if (!renamed) {
        try {
          await unlink(temporary);
        } catch (error) {
          if (errorCode(error) !== "ENOENT") throw error;
        }
      }
    }
  } finally {
    await dir.close();
  }
  return createHash("sha256").update(wire).digest("hex");
}

/** Authenticate the file against an external SHA-256 digest and decrypt its JSON. */
export async function readSnapshot(path: string, key: string, digest: string): Promise<Record<string, unknown>> {
  if (typeof digest !== "string" || digest.length !== 64 || !/^[a-f0-9]{64}$/.test(digest)) {
    throw new Error("Expected snapshot digest must be lowercase SHA-256 hex");
  }
  const encryptionKey = secret(key);
  const target = resolve(path);
  const dir = await directory(dirname(target), false);
  let wire: Buffer;
  try {
    wire = await boundedRead(target);
  } finally {
    await dir.close();
  }
  if (wire.length <= OVERHEAD || wire.length > MAX_WIRE || !wire.subarray(0, MAGIC.length).equals(MAGIC)) {
    throw new Error("Invalid snapshot header or size");
  }
  if (!timingSafeEqual(createHash("sha256").update(wire).digest(), Buffer.from(digest, "hex"))) {
    throw new Error("Snapshot digest mismatch");
  }
  const endNonce = MAGIC.length + NONCE_BYTES;
  const decipher = createDecipheriv("aes-256-gcm", encryptionKey, wire.subarray(MAGIC.length, endNonce), {authTagLength: TAG_BYTES});
  decipher.setAAD(AAD);
  decipher.setAuthTag(wire.subarray(-TAG_BYTES));
  let plaintext: Buffer;
  try {
    plaintext = Buffer.concat([decipher.update(wire.subarray(endNonce, -TAG_BYTES)), decipher.final()]);
  } catch {
    throw new Error("Snapshot authentication failed");
  }
  try {
    const value: unknown = JSON.parse(plaintext.toString("utf8"));
    if (!payload(value).equals(plaintext)) throw new Error("Noncanonical snapshot payload");
    return value as Record<string, unknown>;
  } catch {
    throw new Error("Invalid canonical snapshot payload");
  }
}
