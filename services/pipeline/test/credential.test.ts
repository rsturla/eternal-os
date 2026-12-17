import assert from "node:assert/strict";
import { createVerify, generateKeyPairSync } from "node:crypto";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { build } from "esbuild";
import { convertV4MiniflareOptions, Log, LogLevel, Miniflare } from "miniflare";

const { privateKey, publicKey } = generateKeyPairSync("rsa", {
  modulusLength: 2048,
  publicKeyEncoding: { type: "spki", format: "pem" },
  privateKeyEncoding: { type: "pkcs8", format: "pem" },
});

const bindings = {
  GITHUB_APP_CLIENT_ID: "Iv1.testclient",
  GITHUB_INSTALLATION_ID: "42",
  GITHUB_REPOSITORY_ID: "907",
  GITHUB_APP_PRIVATE_KEY: privateKey,
};

const bundle = await build({
  stdin: {
    contents: `
      import { Credential as Base } from "./src/credential.ts";
      export class Credential extends Base {
        seedExpiringToken() {
          this.ctx.storage.kv.put("installation-token", {
            token: "expiring", expiresAt: Date.now() + 10_000
          });
        }
      }
      export default {
        async fetch(request, env) {
          const method = new URL(request.url).pathname.slice(1);
          const credential = env.CREDENTIAL.getByName("test/installation/repo");
          if (method === "seedExpiringToken") {
            await credential.seedExpiringToken();
            return Response.json(null);
          }
          if (method === "current")
            return Response.json(await credential.current());
          if (method === "refresh") {
            await credential.refresh();
            return Response.json(null);
          }
          throw new Error("unknown method");
        },
      };
    `,
    loader: "ts",
    resolveDir: new URL("..", import.meta.url).pathname,
  },
  bundle: true,
  write: false,
  format: "esm",
  platform: "browser",
  external: ["cloudflare:workers", "node:crypto"],
});

function decodeJwtPart(part: string): Record<string, unknown> {
  return JSON.parse(Buffer.from(part, "base64url").toString("utf8"));
}

async function verifyRequest(request: Request) {
  assert.equal(request.method, "POST");
  assert.equal(
    request.url,
    "https://api.github.com/app/installations/42/access_tokens",
  );
  const authorization = request.headers.get("Authorization");
  assert.ok(authorization, "Authorization header is missing");
  const [scheme, jwt = ""] = authorization.split(" ");
  assert.equal(scheme, "Bearer");
  assert.ok(jwt, "Authorization token is missing");
  const [header = "", claims = "", signature = ""] = jwt.split(".");
  assert.equal(
    header,
    Buffer.from(JSON.stringify({ alg: "RS256", typ: "JWT" })).toString(
      "base64url",
    ),
  );
  const decodedClaims = decodeJwtPart(claims);
  assert.equal(decodedClaims.iss, bindings.GITHUB_APP_CLIENT_ID);
  assert.ok(
    typeof decodedClaims.iat === "number" &&
      decodedClaims.iat <= Math.floor(Date.now() / 1000),
  );
  assert.ok(
    typeof decodedClaims.exp === "number" &&
      decodedClaims.exp - decodedClaims.iat === 600,
  );
  const verifier = createVerify("RSA-SHA256");
  verifier.update(`${header}.${claims}`);
  verifier.end();
  assert.equal(verifier.verify(publicKey, signature, "base64url"), true);

  const body = (await request.json()) as {
    repository_ids: number[];
    permissions: Record<string, string>;
  };
  assert.deepEqual(body.repository_ids, [907]);
  assert.deepEqual(body.permissions, {
    contents: "write",
    pull_requests: "read",
    checks: "read",
    statuses: "read",
  });
}

function tokenResponse(token: string, expiresAt: number) {
  return new Response(
    JSON.stringify({ token, expires_at: new Date(expiresAt).toISOString() }),
    { headers: { "content-type": "application/json" } },
  );
}

async function runtime(
  handler: (request: Request, call: number) => Promise<Response>,
  storage?: string,
) {
  return new Miniflare({
    ...convertV4MiniflareOptions({
      log: new Log(LogLevel.NONE),
      workers: [
        {
          name: "credential",
          modules: true,
          script: bundle.outputFiles[0]!.text,
          compatibilityDate: "2026-06-01",
          compatibilityFlags: ["nodejs_compat"],
          durableObjects: {
            CREDENTIAL: { className: "Credential", useSQLite: true },
          },
          bindings,
          outboundService: handler,
        },
      ],
    }),
    ...(storage ? { resourcePersistencePath: storage } : {}),
  });
}

type Method = "current" | "refresh" | "seedExpiringToken";

async function invoke(mf: Miniflare, method: Method) {
  const response = await mf.dispatchFetch(
    `https://credential.internal/${method}`,
    {
      method: "POST",
      body: JSON.stringify([method]),
    },
  );
  if (!response.ok) throw new Error(await response.text());
  return await response.json();
}

test("refresh validates, stores, and skips a long-lived token", async () => {
  let calls = 0;
  const expiresAt = Date.now() + 60 * 60_000;
  const mf = await runtime(async (request) => {
    calls++;
    await verifyRequest(request);
    return tokenResponse("ghs_first_token", expiresAt);
  });
  try {
    assert.equal(await invoke(mf, "current"), null);
    await invoke(mf, "refresh");
    assert.equal(calls, 1);
    assert.deepEqual(await invoke(mf, "current"), {
      token: "ghs_first_token",
      expiresAt,
    });

    await invoke(mf, "refresh");
    assert.equal(calls, 1);
  } finally {
    await mf.dispose();
  }
});

test("concurrent refreshes share one renewal", async () => {
  let calls = 0;
  const mf = await runtime(async (request) => {
    calls++;
    await verifyRequest(request);
    await new Promise((resolve) => setTimeout(resolve, 50));
    return tokenResponse("ghs_shared_token", Date.now() + 4 * 60_000);
  });
  try {
    await Promise.all([invoke(mf, "refresh"), invoke(mf, "refresh")]);
    assert.equal(calls, 1);
    assert.equal(
      ((await invoke(mf, "current")) as { token: string }).token,
      "ghs_shared_token",
    );
  } finally {
    await mf.dispose();
  }
});

test("a failed renewal preserves the valid prior token", async () => {
  let calls = 0;
  const prior = {
    token: "ghs_prior_token",
    expiresAt: Date.now() + 4 * 60_000,
  };
  const mf = await runtime(async (request) => {
    calls++;
    await verifyRequest(request);
    if (calls === 1) return tokenResponse(prior.token, prior.expiresAt);
    if (calls === 2) return new Response(null, { status: 500 });
    return tokenResponse("short", Date.now() + 20_000);
  });
  try {
    await invoke(mf, "refresh");
    await assert.rejects(invoke(mf, "refresh"), /status 500/);
    assert.deepEqual(await invoke(mf, "current"), prior);
    await assert.rejects(invoke(mf, "refresh"), /unusable installation token/);
    assert.deepEqual(await invoke(mf, "current"), prior);
    assert.equal(calls, 3);
  } finally {
    await mf.dispose();
  }
});

test("a stored token inside the safety margin is withheld without renewal", async (t) => {
  const mf = await runtime(async () => assert.fail("unexpected token request"));
  t.after(() => mf.dispose());
  await invoke(mf, "seedExpiringToken");
  assert.equal(await invoke(mf, "current"), null);
});

test("a valid token survives a runtime restart", async (t) => {
  const storage = await mkdtemp(join(tmpdir(), "credential-do-"));
  t.after(() => rm(storage, { recursive: true, force: true }));
  const expiresAt = Date.now() + 60 * 60_000;
  const handler = async (request: Request) => {
    await verifyRequest(request);
    return tokenResponse("ghs_persisted_token", expiresAt);
  };

  const first = await runtime(handler, storage);
  await invoke(first, "refresh");
  await first.dispose();

  const second = await runtime(handler, storage);
  t.after(() => second.dispose());
  assert.deepEqual(await invoke(second, "current"), {
    token: "ghs_persisted_token",
    expiresAt,
  });
});
