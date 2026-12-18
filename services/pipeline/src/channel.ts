import { CompactSign, compactVerify, importPKCS8, importSPKI } from "jose";
import { z } from "zod";
import { digest, positiveInteger, requireState, sha } from "./evidence.ts";

const path = z
  .string()
  .max(200)
  .regex(
    /^(?:basesystem-[a-zA-Z0-9._+~-]+\.noarch\.rpm|repodata\/[a-zA-Z0-9][a-zA-Z0-9._+-]*)$/,
  );
export const repository = z
  .array(z.strictObject({ path, body: z.base64().min(1) }))
  .min(2)
  .max(24);
export type Repository = z.infer<typeof repository>;
export const pointer = z.strictObject({
  channel: z.string().min(1),
  generation: positiveInteger,
  operation: z.uuid(),
  rollbackOf: positiveInteger.nullable(),
  attempt: positiveInteger,
  tip: sha,
  snapshot: digest,
  files: z
    .array(z.strictObject({ path, hash: digest }))
    .min(2)
    .max(24),
});
export type Pointer = z.infer<typeof pointer>;
const typ = "eternal-release-v1";

export async function signPointer(data: Pointer, privateKey: string) {
  const key = await importPKCS8(privateKey, "ES256");
  return new CompactSign(
    new TextEncoder().encode(JSON.stringify(pointer.parse(data))),
  )
    .setProtectedHeader({ alg: "ES256", typ })
    .sign(key);
}

export async function verifyPointer(
  token: string,
  publicKey: string,
  channel: string,
  minimum: number,
) {
  const key = await importSPKI(publicKey, "ES256");
  const { payload, protectedHeader } = await compactVerify(token, key, {
    algorithms: ["ES256"],
  });
  const data = pointer.parse(JSON.parse(new TextDecoder().decode(payload)));
  requireState(
    protectedHeader.typ === typ &&
      data.channel === channel &&
      data.generation >= minimum,
    "wrong or stale channel pointer",
  );
  return data;
}

export function releasePath(files: Pointer["files"], path: string) {
  // Each object is immutable and clients resolve all files from one pointer.
  const file = files.find((file) => file.path === path);
  requireState(file, "file outside release");
  return "releases/sha256/" + file.hash;
}

export async function fileDigest(bytes: ArrayBuffer | Uint8Array<ArrayBuffer>) {
  const result = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(result), (b) =>
    b.toString(16).padStart(2, "0"),
  ).join("");
}

// Verify once, then use the same generation for every file in the transaction.
export async function pinRelease(
  token: string,
  publicKey: string,
  channel: string,
  minimum: number,
  read: (
    key: string,
    path: string,
    generation: number,
  ) => Promise<ArrayBuffer | null>,
) {
  const data = await verifyPointer(token, publicKey, channel, minimum);
  return {
    generation: data.generation,
    tip: data.tip,
    snapshot: data.snapshot,
    paths: data.files.map((file) => file.path),
    async file(path: string) {
      const key = releasePath(data.files, path);
      const bytes = await read(key, path, data.generation);
      requireState(
        bytes && "releases/sha256/" + (await fileDigest(bytes)) === key,
        "missing or corrupt release file",
      );
      return bytes;
    },
  };
}

// The service binding supplies transport only. Keep trust and the generation
// floor on the consumer, and never follow a redirect to a different release.
export async function pinRepository(
  reader: Pick<Fetcher, "fetch">,
  publicKey: string,
  channel: string,
  minimum: number,
) {
  const get = (path: string) =>
    reader.fetch("https://release.internal/" + path, { redirect: "manual" });
  const current = await get("current");
  requireState(current.status === 200, "release pointer unavailable");
  return pinRelease(
    await current.text(),
    publicKey,
    channel,
    minimum,
    async (_, path, generation) => {
      const response = await get("generations/" + generation + "/" + path);
      return response.status === 200 ? response.arrayBuffer() : null;
    },
  );
}
