// Node release runner only. Keep the manifest and small RPM in one atomic object.
import type { KeyObject } from "node:crypto";
import { signReceipt, verifyReceipt } from "./build-receipt.ts";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, join } from "node:path";
import { z } from "zod";
import {
  buildStore,
  keyHash,
  manifestSchema,
  rpmDigest,
  type BuildKey,
} from "./build-store.ts";
import { requireState } from "./evidence.ts";
import type { BuildResult } from "./one-change.ts";

export interface ArtifactBucket {
  create(path: string, body: string): Promise<void>;
  read(path: string): Promise<string | null>;
}

export const maxObjectBytes = 2 * 1024 * 1024;
const envelope = manifestSchema.extend({
  signature: z.base64().length(88),
  bytes: z.base64().min(1),
});

function pathFor(key: BuildKey) {
  return "previews/release-v2/" + keyHash(key) + ".json";
}

export function buildReplicas(primary: ArtifactBucket, mirror: ArtifactBucket) {
  requireState(primary !== mirror, "distinct build buckets required");
  async function replicate(
    key: BuildKey,
    result: BuildResult,
    signingKey: KeyObject,
  ) {
    const bytes = await readFile(result.rpm);
    requireState(rpmDigest(bytes) === result.snapshot, "RPM digest mismatch");
    const manifest = manifestSchema.parse({
      version: "release-v1",
      key,
      root: result.root,
      snapshot: result.snapshot,
      rpm: basename(result.rpm),
    });
    const body = JSON.stringify(
      envelope.parse({
        ...manifest,
        signature: signReceipt(manifest, signingKey),
        bytes: bytes.toString("base64"),
      }),
    );
    requireState(
      Buffer.byteLength(body) <= maxObjectBytes,
      "preview too large",
    );
    const path = pathFor(key);
    // All writers must agree with the primary before competing for the mirror.
    for (const bucket of [primary, mirror]) {
      await bucket.create(path, body);
      requireState(
        (await bucket.read(path)) === body,
        "build replica conflict",
      );
    }
  }

  async function restore(
    key: BuildKey,
    expected: { root: string; snapshot?: string },
    publicKey: KeyObject,
    dir: string,
  ) {
    const path = pathFor(key);
    const [first, second] = await Promise.all([
      primary.read(path),
      mirror.read(path),
    ]);
    requireState(first && second, "missing build replica");
    requireState(first === second, "build replicas disagree");
    requireState(
      Buffer.byteLength(first) <= maxObjectBytes,
      "preview too large",
    );
    const record = envelope.parse(JSON.parse(first));
    verifyReceipt(record, record.signature, publicKey);
    requireState(
      pathFor(record.key) === path &&
        record.root === expected.root &&
        (expected.snapshot === undefined ||
          record.snapshot === expected.snapshot),
      "unexpected build replica",
    );
    const bytes = Buffer.from(record.bytes, "base64");
    requireState(rpmDigest(bytes) === record.snapshot, "RPM digest mismatch");
    const scratch = await mkdtemp(join(tmpdir(), "restore-preview-"));
    try {
      const rpm = join(scratch, record.rpm);
      await writeFile(rpm, bytes, { flag: "wx", mode: 0o600 });
      return await buildStore(dir).save(key, {
        root: record.root,
        snapshot: record.snapshot,
        rpm,
      });
    } finally {
      await rm(scratch, { recursive: true, force: true });
    }
  }
  return { replicate, restore };
}
export type BuildReplicas = ReturnType<typeof buildReplicas>;
