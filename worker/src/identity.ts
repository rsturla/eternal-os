// Flat ASCII records keep canonical JSON identical to Python domain.identity.
import { z } from "zod";

const sha256 = z.string().regex(/^[0-9a-f]{64}$/);
const git = z.string().regex(/^[0-9a-f]{40}$/);
const id = z.string().regex(/^[1-9][0-9]{0,19}$/);
const identity = z.discriminatedUnion("schema", [
  z.strictObject({
    schema: z.literal("revision/v1"),
    repository: id,
    pr: id,
    head: git,
    tree: git,
    baseline: sha256,
    policy: sha256,
  }),
  z.strictObject({
    schema: z.literal("assignment/v1"),
    revision: sha256,
    work: sha256,
    attempt: z.string().regex(/^[0-9a-f]{32}$/),
    expires: z.string().regex(/^[1-9][0-9]{0,11}$/),
  }),
]);

export type Identity = Readonly<z.infer<typeof identity>>;

export function canonical(value: unknown): string {
  const record = identity.parse(value);
  return JSON.stringify(record, Object.keys(record).sort());
}

export async function digest(record: Identity): Promise<string> {
  const bytes = new TextEncoder().encode(canonical(record));
  const hash = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(hash), (b) =>
    b.toString(16).padStart(2, "0"),
  ).join("");
}

export function read(text: string): Identity {
  const record = identity.parse(JSON.parse(text));
  // Round-trip comparison also rejects duplicate keys and noncanonical escapes.
  if (canonical(record) !== text) throw new Error("Noncanonical identity");
  return Object.freeze(record);
}

export async function verifyAssignment(
  record: Identity,
  expectedDigest: string,
  now: number,
): Promise<void> {
  if (
    !Number.isSafeInteger(now) ||
    now < 0 ||
    record.schema !== "assignment/v1" ||
    Number(record.expires) <= now ||
    (await digest(record)) !== expectedDigest
  ) {
    throw new Error("Expired or mismatched assignment");
  }
}
