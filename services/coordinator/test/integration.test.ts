import assert from "node:assert/strict";
import { createHash, randomUUID } from "node:crypto";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { build } from "esbuild";
import { exportJWK, generateKeyPair, SignJWT } from "jose";
import { Miniflare, convertV4MiniflareOptions } from "miniflare";

test("only one signed update wins and a stale retry cannot overwrite it after restart", async (t) => {
  const directory = await mkdtemp(join(tmpdir(), "coordinator-"));
  const { publicKey, privateKey } = await generateKeyPair("RS256");
  const key = await exportJWK(publicKey);
  const issuer = "https://token.actions.githubusercontent.com";
  const url = "https://coordinator.test/integration";
  const repo = "org/repo";
  const ref = "refs/heads/main";
  const sha = "a".repeat(40);
  const { outputFiles } = await build({
    entryPoints: ["src/index.ts"],
    bundle: true,
    write: false,
    format: "esm",
    external: ["cloudflare:workers"],
  });
  function start() {
    return new Miniflare({
      ...convertV4MiniflareOptions({
        workers: [
          {
            name: "coordinator",
            modules: true,
            script: outputFiles[0]!.text,
            compatibilityDate: "2026-06-01",
            bindings: {
              REPOSITORY: repo,
              REPOSITORY_ID: "1",
              OWNER_ID: "2",
              INTEGRATION_BRANCH: "main",
            },
            durableObjects: {
              DELIVERIES: { className: "Deliveries", useSQLite: true },
            },
            outboundService: async (req: Request) => {
              assert.equal(req.url, issuer + "/.well-known/jwks");
              return Response.json({ keys: [key] });
            },
          },
        ],
      }),
      resourcePersistencePath: directory,
    });
  }
  async function update(version: number, commit: string, workflow = "queue") {
    const body = JSON.stringify({
      version,
      state: { commit, unpublished: [] },
    });
    const token = await new SignJWT({
      repository: repo,
      repository_id: "1",
      repository_owner_id: "2",
      ref,
      runner_environment: "github-hosted",
      event_name: "workflow_run",
      workflow_ref: repo + "/.github/workflows/" + workflow + ".yml@" + ref,
      sha,
      workflow_sha: sha,
    })
      .setProtectedHeader({ alg: "RS256" })
      .setIssuer(issuer)
      .setSubject("repo:" + repo + ":ref:" + ref)
      .setAudience(
        "urn:eternal:integration:" +
          createHash("sha256").update(body).digest("hex"),
      )
      .setJti(randomUUID())
      .setIssuedAt()
      .setNotBefore("0s")
      .setExpirationTime("5m")
      .sign(privateKey);
    return {
      method: "POST",
      body,
      headers: { Authorization: "Bearer " + token },
    };
  }
  let worker = start();
  t.after(async () => {
    try {
      await worker.dispose();
    } finally {
      await rm(directory, { recursive: true, force: true });
    }
  });
  const read = async () => {
    const response = await worker.dispatchFetch(url);
    assert.equal(response.headers.get("cache-control"), "no-store");
    return response.json();
  };
  const [one, two] = await Promise.all([
    update(0, sha),
    update(0, "b".repeat(40)),
  ]);
  assert.equal(
    (await worker.dispatchFetch(url, { ...one, body: two.body })).status,
    403,
  );
  assert.equal(
    (await worker.dispatchFetch(url, await update(0, sha, "coordinator")))
      .status,
    403,
  );
  assert.deepEqual(await read(), { version: 0, state: null });
  const replies = await Promise.all(
    [one, two].map((input) => worker.dispatchFetch(url, input)),
  );
  assert.deepEqual(replies.map((r) => r.status).sort(), [200, 409]);
  const winner = replies[0]!.status === 200 ? one : two;
  const expected = { version: 1, state: JSON.parse(winner.body).state };
  assert.deepEqual(await read(), expected);
  await worker.dispose();
  worker = start();
  assert.deepEqual(await read(), expected);
  assert.equal((await worker.dispatchFetch(url, winner)).status, 409);
  assert.deepEqual(await read(), expected);
  const next = await update(1, "c".repeat(40));
  assert.equal((await worker.dispatchFetch(url, next)).status, 200);
  assert.deepEqual(await read(), {
    version: 2,
    state: JSON.parse(next.body).state,
  });
});
