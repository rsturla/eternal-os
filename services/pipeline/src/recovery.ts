import { z } from "zod";
import { importSPKI, jwtVerify, exportJWK, calculateJwkThumbprint } from "jose";
import {
  digest,
  positiveInteger,
  sha,
  requireState,
  type Trust,
} from "./evidence.ts";

const boundedText = z.string().trim().min(1).max(256);

// Recovery claims stay at the top level. No extra keys are allowed.
export const recoveryClaims = z.strictObject({
  attempt: positiveInteger,
  tip: sha,
  version: positiveInteger,
  policy: digest,
  reason: boundedText,
  iss: z.literal("recovery"),
  aud: z.string().min(1),
  sub: boundedText,
  iat: positiveInteger,
  exp: positiveInteger,
});

export interface Recovery {
  attempt: number;
  tip: string;
  version: number;
  policy: string;
  operator: string;
  reason: string;
  expires: number;
}

// Verify an operator recovery token. Deny by default when no key is set.
export async function verifyRecovery(
  env: Trust & { RECOVERY_KEY?: string },
  token: string,
): Promise<Recovery> {
  requireState(
    typeof token === "string" && token.length <= 8192,
    "invalid recovery token",
  );
  const key = env.RECOVERY_KEY;
  requireState(
    key && env.SCOPE && env.POLICY && env.REVIEW_KEY && env.VERIFIER_KEY,
    "missing recovery configuration",
  );
  const recovery = await importSPKI(key, "ES256", { extractable: true });
  const review = await importSPKI(env.REVIEW_KEY, "ES256", {
    extractable: true,
  });
  const verifier = await importSPKI(env.VERIFIER_KEY, "ES256", {
    extractable: true,
  });
  const thumbs = await Promise.all(
    [recovery, review, verifier].map(async (k) =>
      calculateJwkThumbprint(await exportJWK(k)),
    ),
  );
  requireState(
    new Set(thumbs).size === 3,
    "recovery, review and verifier keys must differ",
  );
  const { payload } = await jwtVerify(token, recovery, {
    algorithms: ["ES256"],
    audience: env.SCOPE,
    issuer: "recovery",
    requiredClaims: ["exp", "iat", "sub"],
  });
  const parsed = recoveryClaims.safeParse(payload);
  requireState(parsed.success, "invalid recovery claims");
  const data = parsed.data;
  requireState(
    data.exp - data.iat <= 300,
    "recovery token lifetime exceeds 300 seconds",
  );
  requireState(
    data.iat <= Math.floor(Date.now() / 1000),
    "recovery token not yet valid",
  );
  requireState(data.policy === env.POLICY, "policy is not installed");
  return {
    attempt: data.attempt,
    tip: data.tip,
    version: data.version,
    policy: data.policy,
    operator: data.sub,
    reason: data.reason,
    expires: data.exp * 1000,
  };
}
