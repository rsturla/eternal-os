import assert from "node:assert/strict";
import { test } from "node:test";
import { exportSPKI, generateKeyPair } from "jose";
import { signRecovery } from "../src/sign-recovery.ts";
import { verifyRecovery } from "../src/recovery.ts";

test("the operator helper signs only the reviewed freeze", async () => {
  const key = await generateKeyPair("ES256");
  const publicKey = async () =>
    exportSPKI((await generateKeyPair("ES256")).publicKey);
  const env = {
    SCOPE: "sandbox/repo/main",
    POLICY: "a".repeat(64),
    REVIEW_KEY: await publicKey(),
    VERIFIER_KEY: await publicKey(),
    RECOVERY_KEY: await exportSPKI(key.publicKey),
  };
  const sign = (state: Parameters<typeof signRecovery>[3]) =>
    signRecovery(
      key.privateKey,
      env.SCOPE,
      env.POLICY,
      state,
      "operator",
      "Incident 42 resolved",
    );
  await assert.rejects(sign({ version: 7 }), /not frozen/);
  const frozen = { id: 4, tip: "b".repeat(40) };
  const token = await sign({ version: 7, frozen });
  const { expires, ...claims } = await verifyRecovery(env, token);
  assert.ok(expires > Date.now() && expires <= Date.now() + 300_000);
  assert.deepEqual(claims, {
    attempt: frozen.id,
    tip: frozen.tip,
    version: 7,
    policy: env.POLICY,
    operator: "operator",
    reason: "Incident 42 resolved",
  });
});

test("the operator helper rejects blank or oversized audit fields before signing", async () => {
  const { privateKey } = await generateKeyPair("ES256");
  const state = { version: 1, frozen: { id: 1, tip: "b".repeat(40) } };
  for (const invalid of ["  ", "a".repeat(257)]) {
    const sign = (operator: string, reason: string) =>
      signRecovery(
        privateKey,
        "sandbox/repo/main",
        "a".repeat(64),
        state,
        operator,
        reason,
      );
    await assert.rejects(sign(invalid, "resolved"), { name: "ZodError" });
    await assert.rejects(sign("operator", invalid), { name: "ZodError" });
  }
});
