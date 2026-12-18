import { z } from "zod";
import { importSPKI, jwtVerify, exportJWK, calculateJwkThumbprint } from "jose";

export const digest = z.string().regex(/^[0-9a-f]{64}$/);
export const sha = z.string().regex(/^[0-9a-f]{40}$/);
export const positiveInteger = z.number().int().positive();
export function requireState(ok: unknown, reason: string): asserts ok {
  if (!ok) throw new Error(reason);
}

export const proposal = z.strictObject({
  parent: sha,
  commits: z.array(sha).min(1).max(128),
  heads: z
    .array(
      z.strictObject({
        pr: positiveInteger,
        head: sha,
        rpmRun: positiveInteger.optional(),
      }),
    )
    .min(1)
    .max(64),
  policy: digest,
});
export type Candidate = z.infer<typeof proposal> & { attempt: number };
export function tip(c: Candidate) {
  return c.commits.at(-1)!;
}

export interface Trust {
  SCOPE: string;
  POLICY: string;
  REVIEW_KEY: string;
  VERIFIER_KEY: string;
}
export const proof = z.strictObject({
  review: z.string().max(32768),
  verification: z.string().max(32768),
});
export type Proof = z.infer<typeof proof>;
const admission = proposal.extend({
  attempt: positiveInteger,
  snapshot: digest,
  root: digest,
});
export type Admission = z.infer<typeof admission>;

// Parse both statements through the same strict schema before comparison.
export async function verify(env: Trust, tokens: Proof) {
  requireState(env.SCOPE && env.POLICY, "missing trust configuration");
  const review = await importSPKI(env.REVIEW_KEY, "ES256", {
    extractable: true,
  });
  const verifier = await importSPKI(env.VERIFIER_KEY, "ES256", {
    extractable: true,
  });
  const keys = await Promise.all(
    [review, verifier].map(async (k) =>
      calculateJwkThumbprint(await exportJWK(k)),
    ),
  );
  requireState(keys[0] !== keys[1], "independent keys required");
  async function read(token: string, key: CryptoKey, issuer: string) {
    const { payload } = await jwtVerify(token, key, {
      algorithms: ["ES256"],
      audience: env.SCOPE,
      issuer,
      requiredClaims: ["exp", "iat"],
      maxTokenAge: "5m",
    });
    return {
      data: admission.parse(payload.admission),
      expiry:
        Math.min(
          positiveInteger.parse(payload.exp),
          positiveInteger.parse(payload.iat) + 300,
        ) * 1000,
    };
  }
  const [a, b] = await Promise.all([
    read(tokens.review, review, "review"),
    read(tokens.verification, verifier, "verifier"),
  ]);
  requireState(
    JSON.stringify(a.data) === JSON.stringify(b.data) &&
      a.data.policy === env.POLICY,
    "evidence mismatch",
  );
  return { data: a.data, expires: Math.min(a.expiry, b.expiry) };
}
export function recordKey(
  env: Pick<Trust, "SCOPE">,
  commit: string,
  attempt: number,
) {
  return (
    "landings/" +
    env.SCOPE +
    "/" +
    sha.parse(commit) +
    "/" +
    positiveInteger.parse(attempt)
  );
}
