import { test } from "node:test";
import assert from "node:assert/strict";
import {
  createPrivateKey,
  createVerify,
  generateKeyPairSync,
} from "node:crypto";
import { installationToken, type GithubAppConfig } from "../src/github-app.ts";

function keyPair() {
  return generateKeyPairSync("rsa", {
    modulusLength: 2048,
    publicKeyEncoding: { type: "spki", format: "pem" },
    privateKeyEncoding: { type: "pkcs8", format: "pem" },
  });
}

const keys = keyPair();

function decodeJwtPart(part: string): Record<string, unknown> {
  return JSON.parse(Buffer.from(part, "base64url").toString("utf8"));
}

function config(overrides: Partial<GithubAppConfig> = {}): GithubAppConfig {
  return {
    clientId: "Iv1.testclient",
    installationId: 42,
    repositoryId: 907,
    privateKey: keys.privateKey,
    ...overrides,
  };
}

const expires_at = new Date(Date.now() + 3600000).toISOString();

function capturedRequest(token: string, expiry = expires_at) {
  return (async (input: RequestInfo | URL, init?: RequestInit) => {
    assert.ok(init, "request init is missing");
    assert.equal(
      String(input),
      "https://api.github.com/app/installations/42/access_tokens",
    );
    assert.equal(init.method, "POST");
    assert.equal(init.redirect, "manual");
    assert.ok(init.signal, "abort signal is missing");
    const headers = init.headers as Record<string, string>;
    const [scheme, jwt] = (headers.Authorization ?? "").split(" ");
    assert.equal(scheme, "Bearer");
    assert.ok(typeof jwt === "string");
    const body = JSON.parse(String(init.body));
    assert.deepEqual(body.repository_ids, [907]);
    assert.deepEqual(body.permissions, {
      contents: "write",
      pull_requests: "read",
      checks: "read",
      statuses: "read",
    });
    return new Response(JSON.stringify({ token, expires_at: expiry }), {
      status: 201,
      headers: { "content-type": "application/json" },
    });
  }) as unknown as typeof fetch;
}

test("returns the token and scopes the request", async () => {
  const expected = "ghs_test_token";
  const got = await installationToken(config(), capturedRequest(expected));
  assert.deepEqual(got, { token: expected, expiresAt: Date.parse(expires_at) });
});

test("mints a valid RS256 JWT bound to the client id", async () => {
  const { privateKey, publicKey } = keys;
  const expected = "ghs_jwt_token";
  let seenJwt = "";
  const request = (async (_input: RequestInfo | URL, init?: RequestInit) => {
    const headers = init!.headers as Record<string, string>;
    seenJwt = (headers.Authorization ?? "").split(" ")[1] ?? "";
    return new Response(JSON.stringify({ token: expected, expires_at }), {
      status: 201,
    });
  }) as unknown as typeof fetch;
  await installationToken(config({ privateKey }), request);

  const parts = seenJwt.split(".");
  assert.equal(parts.length, 3);
  assert.deepEqual(decodeJwtPart(parts[0]!), { alg: "RS256", typ: "JWT" });
  const claims = decodeJwtPart(parts[1]!);
  assert.equal(claims.iss, "Iv1.testclient");
  assert.ok(
    typeof claims.iat === "number" &&
      claims.iat <= Math.floor(Date.now() / 1000),
  );
  assert.ok(
    typeof claims.exp === "number" &&
      claims.exp - (claims.iat as number) === 600,
  );

  const verifier = createVerify("RSA-SHA256");
  verifier.update(`${parts[0]}.${parts[1]}`);
  verifier.end();
  assert.equal(verifier.verify(publicKey, parts[2]!, "base64url"), true);
});

test("rejects a non-2xx status without leaking secrets", async () => {
  const request = (async () =>
    new Response("bad credentials", {
      status: 401,
    })) as unknown as typeof fetch;
  await assert.rejects(
    installationToken(config(), request),
    /failed with status 401/,
  );
});

test("a redirect never forwards the App JWT or issues a second request", async () => {
  let calls = 0;
  const request: typeof fetch = async (_, init) => {
    calls++;
    assert.equal(init?.redirect, "manual");
    return Response.redirect("https://example.invalid/", 307);
  };
  await assert.rejects(
    installationToken(config(), request),
    /failed with status 307/,
  );
  assert.equal(calls, 1);
});

test("rejects a response without a token", async () => {
  const request = (async () =>
    new Response(JSON.stringify({}), {
      status: 201,
    })) as unknown as typeof fetch;
  await assert.rejects(installationToken(config(), request), /had no token/);
});

test("rejects invalid config before any request", async () => {
  let calls = 0;
  const request = (async () => {
    calls++;
    return new Response("{}", { status: 200 });
  }) as unknown as typeof fetch;

  await assert.rejects(
    installationToken(config({ installationId: 0 }), request),
    /invalid installation id/,
  );
  await assert.rejects(
    installationToken(config({ repositoryId: 1.5 }), request),
    /invalid repository id/,
  );
  await assert.rejects(
    installationToken(config({ clientId: "" }), request),
    /invalid github app credentials/,
  );
  await assert.rejects(
    installationToken(config({ privateKey: "" }), request),
    /invalid github app credentials/,
  );
  assert.equal(calls, 0);
});

test("accepts a GitHub-style PKCS#1 RSA key", async () => {
  const privateKey = createPrivateKey(keys.privateKey)
    .export({ format: "pem", type: "pkcs1" })
    .toString();
  assert.equal(
    (
      await installationToken(
        config({ privateKey }),
        capturedRequest("fixture"),
      )
    ).token,
    "fixture",
  );
});

test("rejects invalid or expired credentials", async () => {
  for (const expiry of ["invalid", new Date(0).toISOString()]) {
    await assert.rejects(
      installationToken(config(), capturedRequest("fixture", expiry)),
      /invalid installation token expiry/,
    );
  }
});

test("Actions access is read only when requested for workflow checks", async () => {
  await installationToken(config({ actionsRead: true }), async (_, init) => {
    const body = JSON.parse(String(init?.body));
    assert.equal(body.permissions.actions, "read");
    assert.deepEqual(body.repository_ids, [907]);
    return Response.json({ token: "t", expires_at });
  });
});

test("production evidence reads request no write permission", async () => {
  await installationToken(
    config({ readOnly: true, actionsRead: true }),
    async (_, init) => {
      assert.deepEqual(JSON.parse(String(init?.body)).permissions, {
        actions: "read",
        pull_requests: "read",
        checks: "read",
        statuses: "read",
        contents: "read",
      });
      return Response.json({ token: "test", expires_at });
    },
  );
});

test("only the branch updater asks for pull request write access", async () => {
  await installationToken(config({ rebase: true }), async (_, init) => {
    const payload = JSON.parse(String(init?.body));
    assert.deepEqual(payload, {
      repository_ids: [907],
      permissions: { contents: "write", pull_requests: "write" },
    });
    return Response.json({ token: "test", expires_at });
  });
  await assert.rejects(
    installationToken(config({ rebase: true, readOnly: true }), async () =>
      assert.fail(),
    ),
    /incompatible/,
  );
});
