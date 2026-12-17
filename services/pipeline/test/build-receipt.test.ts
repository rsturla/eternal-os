import assert from "node:assert/strict";
import { generateKeyPairSync } from "node:crypto";
import { chmod, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import {
  receiptKey,
  signReceipt,
  verifyReceipt,
} from "../src/build-receipt.ts";

const record = {
  version: "release-v1" as const,
  key: {
    repositoryId: "1",
    branch: "main",
    change: {
      pr: 1,
      head: "1".repeat(40),
      parent: "2".repeat(40),
      policy: "3".repeat(64),
    },
    fixture: "4".repeat(40),
    tool: "5".repeat(64),
  },
  root: "a".repeat(64),
  snapshot: "b".repeat(64),
  rpm: "basesystem-12-2.eternal.noarch.rpm",
};

test("receipt binds the build, filename and both digests across redelivery", () => {
  const { privateKey, publicKey } = generateKeyPairSync("ed25519");
  const signature = signReceipt(record, privateKey);
  assert.equal(signReceipt(record, privateKey), signature);
  verifyReceipt(record, signature, publicKey);
  for (const patch of [
    { key: { ...record.key, tool: "c".repeat(64) } },
    {
      key: {
        ...record.key,
        change: { ...record.key.change, policy: "d".repeat(64) },
      },
    },
    { root: "e".repeat(64) },
    { snapshot: "f".repeat(64) },
    { rpm: "other.rpm" },
  ])
    assert.throws(
      () => verifyReceipt({ ...record, ...patch }, signature, publicKey),
      /invalid build receipt/,
    );
  assert.throws(
    () => verifyReceipt(record, signature, privateKey),
    /wrong receipt key/,
  );
  assert.throws(() => signReceipt(record, publicKey), /wrong receipt key/);
  assert.throws(
    () =>
      signReceipt(
        record,
        generateKeyPairSync("ec", { namedCurve: "P-256" }).privateKey,
      ),
    /wrong receipt key/,
  );
});

test("only the builder reads a private key and its file must be private", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "receipt-keys-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const { privateKey, publicKey } = generateKeyPairSync("ed25519");
  const secret = join(dir, "private.pem");
  const pinned = join(dir, "public.pem");
  await writeFile(secret, privateKey.export({ format: "pem", type: "pkcs8" }), {
    mode: 0o600,
  });
  await writeFile(pinned, publicKey.export({ format: "pem", type: "spki" }));
  const signed = signReceipt(record, await receiptKey(secret, "private"));
  verifyReceipt(record, signed, await receiptKey(pinned, "public"));
  await assert.rejects(receiptKey(secret, "public"));
  await assert.rejects(receiptKey(pinned, "private"));
  await assert.rejects(receiptKey("relative", "public"));
  await chmod(secret, 0o644);
  await assert.rejects(receiptKey(secret, "private"), /must be private/);
});
