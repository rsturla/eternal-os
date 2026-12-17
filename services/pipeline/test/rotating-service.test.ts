import { test } from "node:test";
import assert from "node:assert/strict";
import { rotatingService } from "../src/rotating-service.ts";
import type { GithubServiceTarget } from "../src/rotating-service.ts";
import type { InstallationToken } from "../src/github-app.ts";

const target: GithubServiceTarget = {
  gitDir: "/unused",
  branch: "main",
  repository: "fixture/repo",
  requiredChecks: [],
};

function token(name: string, expiresAt: number): InstallationToken {
  return { token: name, expiresAt };
}

function request(path: string) {
  return new Request(`https://git.internal${path}`, { method: "POST" });
}

function makeService() {
  const credentials: InstallationToken[] = [];
  const seenRequests: Request[] = [];
  const handlers: Array<(request: Request) => Promise<Response>> = [];
  const make = (_target: typeof target, credential: InstallationToken) => {
    credentials.push(credential);
    const handler = async (request: Request) => {
      seenRequests.push(request);
      return new Response(`${credentials.length}:${await request.text()}`, {
        status: 200,
      });
    };
    handlers.push(handler);
    return handler;
  };
  return { credentials, handlers, make, seenRequests };
}

test("refreshes once on startup and only near expiry", async (t) => {
  let now = 1_000_000;
  t.mock.method(Date, "now", () => now);
  const loads: InstallationToken[] = [];
  const { make } = makeService();
  const adapter = rotatingService(
    target,
    async () => {
      loads.push(token(`token-${loads.length + 1}`, now + 3600_000));
      return loads[loads.length - 1]!;
    },
    make,
  );

  await adapter.refresh();
  assert.equal(loads.length, 1);

  await adapter.refresh();
  assert.equal(loads.length, 1);

  now = loads[0]!.expiresAt - 5 * 60_000;
  await adapter.refresh();
  assert.equal(loads.length, 2);
  assert.equal(loads[1]!.token, "token-2");
});

test("concurrent refreshes share one load and one service", async (t) => {
  const now = 1_000_000;
  t.mock.method(Date, "now", () => now);
  let releaseLoad: (() => void) | undefined;
  const loadCalls: string[] = [];
  const { credentials, make } = makeService();
  const adapter = rotatingService(
    target,
    async () => {
      loadCalls.push("started");
      await new Promise<void>((resolve) => (releaseLoad = resolve));
      return token("shared", now + 3600_000);
    },
    make,
  );

  const first = adapter.refresh();
  const second = adapter.refresh();
  releaseLoad?.();
  await Promise.all([first, second]);

  assert.deepEqual(loadCalls, ["started"]);
  assert.deepEqual(credentials, [token("shared", now + 3600_000)]);
});

test("requests keep the previous handler while refresh runs", async (t) => {
  let now = 1_000_000;
  t.mock.method(Date, "now", () => now);
  const { make, seenRequests } = makeService();
  const adapter = rotatingService(
    target,
    async () => token("replacement", now + 3600_000),
    make,
  );
  await adapter.refresh();

  now += 3600_000 - 4 * 60_000;
  const refreshing = adapter.refresh();
  const original = new Request("https://git.internal/push", {
    method: "POST",
    body: "first payload",
  });
  assert.equal(await (await adapter.fetch(original)).text(), "1:first payload");
  await refreshing;

  assert.equal(seenRequests.length, 1);
  assert.equal(seenRequests[0], original);
  assert.equal(
    await (
      await adapter.fetch(
        new Request("https://git.internal/push", {
          method: "POST",
          body: "second payload",
        }),
      )
    ).text(),
    "2:second payload",
  );
});

test("refresh failures preserve a valid handler and recover later", async (t) => {
  let now = 1_000_000;
  t.mock.method(Date, "now", () => now);
  let loads = 0;
  const { make } = makeService();
  const adapter = rotatingService(
    target,
    async () => {
      loads++;
      if (loads === 1) return token("first", now + 10 * 60_000);
      if (loads === 2) throw Error("token unavailable");
      return token("second", now + 3600_000);
    },
    make,
  );

  await adapter.refresh();
  now = now + 6 * 60_000;
  const failed = adapter.refresh();
  const concurrent = adapter.refresh();
  await Promise.all([
    assert.rejects(failed, /token unavailable/),
    assert.rejects(concurrent, /token unavailable/),
  ]);
  assert.equal(loads, 2);
  assert.equal(await (await adapter.fetch(request("/read"))).text(), "1:");

  await adapter.refresh();
  assert.equal(await (await adapter.fetch(request("/verify"))).text(), "2:");
});

test("invalid or near-expired replacements do not replace a valid handler", async (t) => {
  let now = 1_000_000;
  t.mock.method(Date, "now", () => now);
  const replacements: InstallationToken[] = [
    { token: "", expiresAt: now + 3600_000 },
    token("near-expired", now + 30_000),
    token("replacement", now + 3600_000),
  ];
  const { make } = makeService();
  let loads = 0;
  const adapter = rotatingService(
    target,
    async () => {
      loads++;
      if (loads === 1) return token("initial", now + 3600_000);
      const replacement = replacements.shift();
      if (!replacement) throw Error("replacement unavailable");
      return replacement;
    },
    make,
  );
  await adapter.refresh();

  now += 3600_000 - 4 * 60_000;
  await assert.rejects(adapter.refresh(), /invalid installation token/);
  await assert.rejects(adapter.refresh(), /invalid installation token/);
  assert.equal(await (await adapter.fetch(request("/push"))).text(), "1:");

  await adapter.refresh();
  assert.equal(await (await adapter.fetch(request("/push"))).text(), "2:");
  assert.deepEqual(replacements, []);
});

test("dispatch fails closed before a send and never loads credentials", async (t) => {
  let now = 1_000_000;
  t.mock.method(Date, "now", () => now);
  const { handlers, make } = makeService();
  const adapter = rotatingService(
    target,
    async () => {
      throw Error("unexpected load");
    },
    make,
  );

  const startup = await adapter.fetch(request("/push"));
  assert.equal(startup.status, 200);
  assert.equal(await startup.json(), "unavailable");
  assert.equal((await adapter.fetch(request("/read"))).status, 503);
  assert.equal((await adapter.fetch(request("/verify"))).status, 503);
  assert.equal((await adapter.fetch(request("/push?extra"))).status, 404);
  assert.equal(handlers.length, 0);

  const { make: makeValid } = makeService();
  const issued = token("valid", now + 3600_000);
  const valid = rotatingService(target, async () => issued, makeValid);
  await valid.refresh();
  // Mutating the loader's object cannot extend the installed expiry.
  issued.expiresAt += 3600_000;
  now += 3600_000 - 30_000;
  const expiring = await valid.fetch(request("/push"));
  assert.equal(expiring.status, 200);
  assert.equal(await expiring.json(), "unavailable");
  assert.equal((await valid.fetch(request("/read"))).status, 503);
});

test("a synchronous loader failure does not block the next refresh", async () => {
  let calls = 0;
  const { make } = makeService();
  const adapter = rotatingService(
    target,
    () => {
      if (++calls === 1) throw new Error("loader unavailable");
      return Promise.resolve(token("replacement", Date.now() + 3600_000));
    },
    make,
  );
  await assert.rejects(adapter.refresh(), /loader unavailable/);
  await adapter.refresh();
  assert.equal((await adapter.fetch(request("/read"))).status, 200);
});
