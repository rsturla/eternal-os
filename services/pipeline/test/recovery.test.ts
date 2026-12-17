import { test } from "node:test";
import assert from "node:assert/strict";
import { SignJWT, generateKeyPair, exportSPKI } from "jose";
import { verifyRecovery } from "../src/recovery.ts";
import type { Trust } from "../src/evidence.ts";

const scope = "test/eternal/main",
  policy = "a".repeat(64);
const tip = "0123456789abcdef0123456789abcdef01234567";
const review = await generateKeyPair("ES256"),
  verifier = await generateKeyPair("ES256"),
  recovery = await generateKeyPair("ES256");
const REVIEW_KEY = await exportSPKI(review.publicKey),
  VERIFIER_KEY = await exportSPKI(verifier.publicKey),
  RECOVERY_KEY = await exportSPKI(recovery.publicKey);
const NOW = Math.floor(Date.now() / 1000);

function env(over: Partial<Trust & { RECOVERY_KEY?: string }> = {}) {
  return {
    SCOPE: scope,
    POLICY: policy,
    REVIEW_KEY,
    VERIFIER_KEY,
    RECOVERY_KEY,
    ...over,
  };
}

interface Options {
  audience?: string;
  issuer?: string;
  subject?: string;
  iat?: number;
  exp?: number | null;
}

// Sign a recovery token. Options and claim overrides replace the defaults.
async function sign(
  key: CryptoKey = recovery.privateKey,
  opts: Options = {},
  claims: Record<string, unknown> = {},
) {
  const iat = opts.iat ?? NOW;
  let builder = new SignJWT({
    attempt: 1,
    tip,
    version: 2,
    policy,
    reason: "review restored",
    ...claims,
  })
    .setProtectedHeader({ alg: "ES256" })
    .setIssuer(opts.issuer ?? "recovery")
    .setAudience(opts.audience ?? scope)
    .setSubject(opts.subject ?? "alice")
    .setIssuedAt(iat);
  if (opts.exp !== null) {
    builder = builder.setExpirationTime(opts.exp ?? iat + 120);
  }
  return builder.sign(key);
}

test("accepts a valid recovery token", async () => {
  const result = await verifyRecovery(env(), await sign());
  assert.deepEqual(result, {
    attempt: 1,
    tip,
    version: 2,
    policy,
    operator: "alice",
    reason: "review restored",
    expires: (NOW + 120) * 1000,
  });
});

test("denies when no recovery key is installed", async () => {
  const { RECOVERY_KEY: _drop, ...without } = env();
  await assert.rejects(verifyRecovery(without, await sign()));
});

test("requires two distinct admission keys during recovery", async () => {
  const token = await sign();
  for (const key of ["REVIEW_KEY", "VERIFIER_KEY"]) {
    await assert.rejects(
      verifyRecovery(env({ [key]: "" }), token),
      /missing recovery configuration/,
    );
  }
  await assert.rejects(
    verifyRecovery(env({ VERIFIER_KEY: REVIEW_KEY }), token),
    /must differ/,
  );
});

test("denies a recovery key equal to a trust key", async () => {
  await assert.rejects(
    verifyRecovery(
      env({ RECOVERY_KEY: REVIEW_KEY }),
      await sign(review.privateKey),
    ),
    /must differ/,
  );
  await assert.rejects(
    verifyRecovery(
      env({ RECOVERY_KEY: VERIFIER_KEY }),
      await sign(verifier.privateKey),
    ),
    /must differ/,
  );
});

test("denies a token signed with another key", async () => {
  await assert.rejects(verifyRecovery(env(), await sign(verifier.privateKey)));
});

test("denies a wrong audience or issuer", async () => {
  await assert.rejects(
    verifyRecovery(
      env(),
      await sign(recovery.privateKey, { audience: "other/scope" }),
    ),
  );
  await assert.rejects(
    verifyRecovery(
      env(),
      await sign(recovery.privateKey, { issuer: "review" }),
    ),
  );
});

test("denies missing or nested claims", async () => {
  const nested = await sign(
    recovery.privateKey,
    {},
    {
      attempt: undefined,
      recovery: { attempt: 1, tip, version: 2, policy, reason: "nested" },
    },
  );
  await assert.rejects(verifyRecovery(env(), nested));
  await assert.rejects(
    verifyRecovery(env(), await sign(recovery.privateKey, { exp: null })),
  );
});

test("denies a lifetime longer than 300 seconds", async () => {
  await assert.rejects(
    verifyRecovery(
      env(),
      await sign(recovery.privateKey, { iat: NOW, exp: NOW + 301 }),
    ),
  );
});

test("denies a token issued in the future", async () => {
  await assert.rejects(
    verifyRecovery(
      env(),
      await sign(recovery.privateKey, { iat: NOW + 60, exp: NOW + 120 }),
    ),
  );
});

test("denies a policy that is not installed", async () => {
  const token = await sign(
    recovery.privateKey,
    {},
    {
      policy: "b".repeat(64),
    },
  );
  await assert.rejects(verifyRecovery(env(), token));
});

test("denies invalid claim values", async () => {
  const cases: Record<string, unknown>[] = [
    { attempt: 0 },
    { attempt: 1.5 },
    { attempt: "1" },
    { version: -1 },
    { tip: "not-hex" },
    { tip: tip.slice(0, 39) },
    { reason: "  " },
    { reason: "x".repeat(257) },
    { extra: true },
  ];
  for (const claims of cases) {
    await test("rejects " + JSON.stringify(claims), async () => {
      await assert.rejects(
        verifyRecovery(env(), await sign(recovery.privateKey, {}, claims)),
      );
    });
  }
});

test("denies a blank operator subject", async () => {
  await assert.rejects(
    verifyRecovery(env(), await sign(recovery.privateKey, { subject: " " })),
  );
});

test("rejects oversized input before verifying the signature", async () => {
  await assert.rejects(
    verifyRecovery(env(), "x".repeat(8193)),
    /invalid recovery token/,
  );
});
