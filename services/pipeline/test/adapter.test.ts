import { chmod, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import assert from "node:assert/strict";
import type { Server } from "node:http";
import {
  parseAdapterConfig,
  startAdapter,
  type RotatingService,
} from "../src/adapter.ts";

const validEnvironment = {
  GIT_DIR_PATH: "/srv/repo.git",
  GITHUB_REPOSITORY: "owner/repo",
  GIT_BRANCH: "release/1.0",
  REQUIRED_CHECKS: '[{"name":"build","appId":123}]',
  GITHUB_CLIENT_ID: "Iv1.fixture",
  GITHUB_INSTALLATION_ID: "42",
  GITHUB_REPOSITORY_ID: "907",
  GITHUB_PRIVATE_KEY_FILE: "/keys/github.pem",
  GIT_SECRET_FILE: "/keys/git.secret",
};

function environment(overrides: Record<string, string> = {}) {
  return { ...validEnvironment, ...overrides };
}

function fakeServer() {
  return {
    closeIdleConnectionsCalled: false,
    closed: false,
    close(callback: (error?: Error) => void) {
      this.closed = true;
      callback();
    },
    closeIdleConnections() {
      this.closeIdleConnectionsCalled = true;
    },
  } as {
    closeIdleConnectionsCalled: boolean;
    closed: boolean;
    close: Server["close"];
    closeIdleConnections: () => void;
  };
}

function fixtures() {
  const server = fakeServer();
  const refreshes: Array<Promise<void> | Error> = [];
  const loads: unknown[] = [];
  const reports: string[] = [];
  const timers: Array<{ run: () => void }> = [];
  const signalListeners: Array<() => void | Promise<void>> = [];
  let serviceTarget: unknown;
  let serviceLoad: (() => Promise<unknown>) | undefined;
  let service: RotatingService;
  let serverFetch: RotatingService["fetch"] | undefined;
  let serverSecret: string | undefined;
  let listened = false;
  let currentRefresh = 0;
  let refreshCount = 0;

  service = {
    fetch: async () => new Response("fixture"),
    refresh: async () => {
      await serviceLoad?.();
      refreshCount++;
      const refresh = refreshes[currentRefresh];
      currentRefresh++;
      if (refresh instanceof Error) throw refresh;
      return refresh ?? Promise.resolve();
    },
  };

  return {
    service,
    get serviceTarget() {
      return serviceTarget;
    },
    server,
    refreshes,
    loads,
    reports,
    timers,
    signalListeners,
    assertStarted() {
      assert.equal(listened, true);
      assert.equal(timers.length, 1);
      assert.equal(server.closed, false);
      assert.equal(refreshCount, 1);
    },
    options: {
      env: validEnvironment,
      readFile: async (path: string) => {
        if (path === "/keys/github.pem") return "private-key";
        if (path === "/keys/git.secret") return `${"a".repeat(64)}\n`;
        throw new Error("unexpected file");
      },
      loadToken: async (config: unknown) => {
        loads.push(config);
        return { token: "installation-token", expiresAt: Date.now() + 60_000 };
      },
      makeService: (target: unknown, load: () => Promise<unknown>) => {
        serviceTarget = target;
        serviceLoad = load;
        return service;
      },
      makeServer: (fetch: RotatingService["fetch"], secret: string) => {
        serverFetch = fetch;
        serverSecret = secret;
        return server as unknown as Server;
      },
      listen: async () => {
        listened = true;
      },
      close: async () => {
        assert.equal(server.closeIdleConnectionsCalled, false);
        server.closeIdleConnections();
        server.closed = true;
      },
      report: (message: string) => reports.push(message),
      scheduler: {
        setInterval: (callback: () => void, intervalMs: number) => {
          assert.equal(intervalMs, 60_000);
          const timer = { run: callback };
          timers.push(timer);
          return timer;
        },
        clearInterval: (timer: unknown) => {
          assert.equal(timer, timers.at(-1));
        },
      },
      signals: {
        once: (_signal: "SIGTERM", listener: () => void | Promise<void>) => {
          signalListeners.push(listener);
        },
        off: (_signal: "SIGTERM", listener: () => void | Promise<void>) => {
          const index = signalListeners.indexOf(listener);
          assert.ok(index !== -1);
          signalListeners.splice(index, 1);
        },
      },
    },
    verifyServer() {
      assert.ok(serverFetch);
      assert.equal(serverSecret, "a".repeat(64));
    },
  };
}

test("validates the explicit adapter configuration strictly", () => {
  assert.deepEqual(parseAdapterConfig(environment()).requiredChecks, [
    { name: "build", appId: 123 },
  ]);
  assert.deepEqual(
    parseAdapterConfig(environment({ REQUIRED_CHECKS: "[]" })).requiredChecks,
    [],
  );
  assert.deepEqual(
    parseAdapterConfig(
      environment({ REQUIRED_CHECKS: '[{"name":"status","appId":null}]' }),
    ).requiredChecks,
    [{ name: "status", appId: null }],
  );

  const invalid = [
    environment({ GIT_DIR_PATH: "repo.git" }),
    environment({ GITHUB_REPOSITORY: "owner/repo/extra" }),
    environment({ GITHUB_REPOSITORY: "owner/../repo" }),
    environment({ GIT_BRANCH: "../main" }),
    environment({ GITHUB_INSTALLATION_ID: "0" }),
    environment({ GITHUB_INSTALLATION_ID: "1.5" }),
    environment({ GITHUB_REPOSITORY_ID: "not-a-number" }),
    environment({ REQUIRED_CHECKS: "null" }),
    environment({ REQUIRED_CHECKS: '{"name":"build"}' }),
    environment({ REQUIRED_CHECKS: '[{"name":"build","appId":"123"}]' }),
    environment({
      REQUIRED_CHECKS: '[{"name":"build","appId":123,"extra":1}]',
    }),
    environment({ GITHUB_PRIVATE_KEY_FILE: "relative.pem" }),
    environment({ GIT_SECRET_FILE: "relative.secret" }),
  ];
  for (const value of invalid) {
    assert.throws(
      () => parseAdapterConfig(value),
      /invalid adapter environment/,
    );
  }
});

test("refreshes before listening and composes the token loader", async () => {
  const fixture = fixtures();
  const running = await startAdapter(fixture.options);
  fixture.assertStarted();
  fixture.verifyServer();
  assert.deepEqual(fixture.serviceTarget, {
    gitDir: "/srv/repo.git",
    branch: "release/1.0",
    repository: "owner/repo",
    requiredChecks: [{ name: "build", appId: 123 }],
  });

  await running.stop();
  assert.equal(fixture.server.closed, true);
  assert.equal(fixture.timers.length, 1);
  assert.deepEqual(fixture.signalListeners, []);
  assert.deepEqual(fixture.loads, [
    {
      clientId: "Iv1.fixture",
      installationId: 42,
      repositoryId: 907,
      privateKey: "private-key",
    },
  ]);
});

test("a failed first refresh never starts the server", async () => {
  const fixture = fixtures();
  let serverStarted = false;
  const failingOptions = {
    ...fixture.options,
    makeService: () => {
      return {
        fetch: async () => new Response(null),
        refresh: async () => {
          throw new Error("token failure with private-key");
        },
      } satisfies RotatingService;
    },
    makeServer: () => {
      serverStarted = true;
      return fixture.server as unknown as Server;
    },
  };

  await assert.rejects(startAdapter(failingOptions), {
    message: "token failure with private-key",
  });
  assert.equal(serverStarted, false);
  assert.equal(fixture.timers.length, 0);
});

test("scheduled refresh failures use generic reporting", async () => {
  const fixture = fixtures();
  fixture.refreshes.push(
    Promise.resolve(),
    new Error("secret installation-token"),
  );
  const running = await startAdapter(fixture.options);
  fixture.timers[0]!.run();

  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(fixture.reports, ["adapter refresh failed"]);
  await running.stop();
});

test("SIGTERM shuts down the listener gracefully once", async () => {
  const fixture = fixtures();
  await startAdapter(fixture.options);
  assert.equal(fixture.signalListeners.length, 1);
  const stop = fixture.signalListeners[0]!;
  await stop();
  await stop();

  assert.equal(fixture.server.closed, true);
  assert.equal(fixture.server.closeIdleConnectionsCalled, true);
  assert.deepEqual(fixture.signalListeners, []);
});

test("the host refuses credentials readable by other accounts", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "adapter-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const key = join(dir, "app.pem");
  const secret = join(dir, "secret");
  await writeFile(key, "fixture", { mode: 0o600 });
  await writeFile(secret, "a".repeat(64), { mode: 0o600 });
  const env = environment({
    GITHUB_PRIVATE_KEY_FILE: key,
    GIT_SECRET_FILE: secret,
  });
  for (const path of [key, secret]) {
    await chmod(path, 0o640);
    await assert.rejects(
      startAdapter({
        env,
        loadToken: async () => {
          throw Error("unexpected token request");
        },
      }),
      /credential file must be private/,
    );
    await chmod(path, 0o600);
  }
});

test("an explicit empty check policy warns at startup", async () => {
  const fixture = fixtures();
  const running = await startAdapter({
    ...fixture.options,
    env: environment({ REQUIRED_CHECKS: "[]" }),
  });
  assert.deepEqual(fixture.reports, [
    "REQUIRED_CHECKS is empty. No GitHub checks will be enforced.",
  ]);
  await running.stop();
});
