import {
  createPrivateKey,
  createPublicKey,
  sign,
  verify,
  type KeyObject,
} from "node:crypto";
import { open } from "node:fs/promises";
import { isAbsolute } from "node:path";
import { keyHash, manifestSchema } from "./build-store.ts";
import { requireState } from "./evidence.ts";
import type { z } from "zod";

type Manifest = z.infer<typeof manifestSchema>;

// A reproducible statement about immutable bytes. It never grants admission.
function statement(record: Manifest) {
  return Buffer.from(
    JSON.stringify([
      "eternal-os/release-receipt/v1",
      record.version,
      keyHash(record.key),
      record.root,
      record.snapshot,
      record.rpm,
    ]),
  );
}

function checkKey(key: KeyObject, type: "private" | "public") {
  requireState(
    key.type === type && key.asymmetricKeyType === "ed25519",
    "wrong receipt key",
  );
}

export function signReceipt(record: Manifest, key: KeyObject) {
  checkKey(key, "private");
  return sign(null, statement(record), key).toString("base64");
}

export function verifyReceipt(
  record: Manifest,
  signature: string,
  key: KeyObject,
) {
  checkKey(key, "public");
  requireState(
    verify(null, statement(record), key, Buffer.from(signature, "base64")),
    "invalid build receipt",
  );
}

export async function receiptKey(path: string, type: "private" | "public") {
  requireState(isAbsolute(path), "receipt key path must be absolute");
  const file = await open(path, "r");
  try {
    const info = await file.stat();
    requireState(
      info.isFile() && info.size <= 8192,
      "invalid receipt key file",
    );
    if (type === "private")
      requireState((info.mode & 0o077) === 0, "receipt key must be private");
    const pem = (await file.readFile("utf8")).trim();
    // createPublicKey also accepts private keys. Keep them off the reader.
    const label = type === "private" ? "PRIVATE KEY" : "PUBLIC KEY";
    requireState(
      pem.startsWith("-----BEGIN " + label + "-----") &&
        pem.endsWith("-----END " + label + "-----") &&
        !pem.slice(5).includes("-----BEGIN"),
      "wrong receipt key file",
    );
    const key =
      type === "private" ? createPrivateKey(pem) : createPublicKey(pem);
    checkKey(key, type);
    return key;
  } finally {
    await file.close();
  }
}
