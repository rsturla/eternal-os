// Operator-side helper. The Worker receives only the public key and token.
import { SignJWT } from "jose";
import { recoveryClaims } from "./recovery.ts";

export async function signRecovery(
  key: CryptoKey,
  scope: string,
  policy: string,
  state: { version: number; frozen?: { id: number; tip: string } },
  operator: string,
  reason: string,
) {
  if (!state.frozen) throw new Error("branch is not frozen");
  const { id: attempt, tip } = state.frozen;
  const now = Math.floor(Date.now() / 1000);
  const claims = recoveryClaims.parse({
    attempt,
    tip,
    version: state.version,
    policy,
    reason,
    iss: "recovery",
    sub: operator,
    aud: scope,
    iat: now,
    exp: now + 300,
  });
  return new SignJWT(claims).setProtectedHeader({ alg: "ES256" }).sign(key);
}
