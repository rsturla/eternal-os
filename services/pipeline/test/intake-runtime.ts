/// <reference lib="es2024.promise" />
import assert from "node:assert/strict";
import { createHmac, randomBytes, randomUUID } from "node:crypto";
import { setTimeout as delay } from "node:timers/promises";
import { build } from "esbuild";
import { convertV4MiniflareOptions, Miniflare } from "miniflare";
import type { BuildRequest } from "../src/preview-build.ts";
import type { Change } from "../src/one-change.ts";

export function pullRequest(parent: string, head: string) {
  const repo = { id: 1, full_name: "owner/repo" };
  return {
    number: 1,
    state: "open",
    draft: false,
    commits: 1,
    base: { ref: "main", sha: parent, repo },
    head: { ref: "change", sha: head, repo },
  };
}

export async function intakeRuntime(
  read: () => Promise<Response>,
  storage?: string,
  options: {
    expirePending?: boolean;
    failFirstSend?: boolean;
    consume?: (body: unknown) => Promise<void>;
  } = {},
) {
  const bundle = await build({
    ...(options.expirePending || options.failFirstSend
      ? {
          stdin: {
            resolveDir: process.cwd(),
            contents: `export { default, PreviewReader } from "./src/intake.ts";
        import { Preview as Base } from "./src/preview.ts";
        export class Preview extends Base {
          constructor(ctx, env) {
            if (${!!options.failFirstSend}) {
              const queue = env.PREVIEW_BUILDS;
              env = {...env, PREVIEW_BUILDS: {async send(body) {
                if (!ctx.storage.kv.get("failedOnce")) {
                  ctx.storage.kv.put("failedOnce", true);
                  throw new Error("queue temporarily unavailable");
                }
                return queue.send(body);
              }}};
            }
            super(ctx, env);
          }
          async alarm() {
            if (!${!!options.expirePending}) return super.alarm();
            const state = await this.ctx.storage.get("state");
            await this.ctx.storage.put("state", { ...state, deadline: Date.now() - 1 });
            await super.alarm();
          }
        }`,
          },
        }
      : { entryPoints: ["src/intake.ts"] }),
    bundle: true,
    write: false,
    platform: "browser",
    format: "esm",
    external: ["cloudflare:workers"],
  });
  const secret = randomBytes(32).toString("hex");
  const mf = new Miniflare({
    ...convertV4MiniflareOptions({
      workers: [
        {
          // Only the test driver exposes preview status to the test process.
          name: "test",
          modules: true,
          compatibilityDate: "2026-06-01",
          serviceBindings: {
            INTAKE: "intake",
            READER: { name: "intake", entrypoint: "PreviewReader" },
          },
          script: `export default {async fetch(req,env){
          if(new URL(req.url).pathname==="/test-build") return Response.json(await env.READER.buildRequest(1));
          if(new URL(req.url).pathname==="/test-status") return Response.json(await env.READER.status(1));
          return env.INTAKE.fetch(req);
        }}`,
        },
        {
          name: "intake",
          ...(options.consume
            ? { queueProducers: { PREVIEW_BUILDS: "preview-builds" } }
            : {}),
          modules: true,
          compatibilityDate: "2026-06-01",
          script: bundle.outputFiles[0]!.text,
          bindings: {
            GITHUB_REPOSITORY: "owner/repo",
            GITHUB_REPOSITORY_ID: "1",
            GITHUB_BRANCH: "main",
            POLICY: "a".repeat(64),
            GITHUB_WEBHOOK_SECRET: secret,
            GITHUB_READ_TOKEN: "read-only",
          },
          durableObjects: {
            PREVIEWS: { className: "Preview", useSQLite: true },
          },
          outboundService: async (req: Request) => {
            assert.equal(req.method, "GET");
            assert.equal(
              req.url,
              "https://api.github.com/repos/owner/repo/pulls/1",
            );
            assert.equal(req.headers.get("authorization"), "Bearer read-only");
            return read();
          },
        },
        ...(options.consume
          ? [
              {
                name: "runner",
                modules: true,
                compatibilityDate: "2026-06-01",
                queueConsumers: {
                  "preview-builds": { maxBatchSize: 1, maxRetries: 0 },
                },
                serviceBindings: {
                  NATIVE: async (req: Request) => {
                    await options.consume!(await req.json());
                    return new Response(null, { status: 204 });
                  },
                },
                script: `export default {async queue(batch,env){
            for (const message of batch.messages) {
              const response = await env.NATIVE.fetch("https://runner.test/", {
                method:"POST",body:JSON.stringify(message.body)
              });
              if(!response.ok) throw new Error("native build failed");
            }
          }}`,
              },
            ]
          : []),
      ],
    }),
    ...(storage ? { resourcePersistencePath: storage } : {}),
  });

  async function deliver(
    payload: ReturnType<typeof pullRequest>,
    key = secret,
  ) {
    const body = JSON.stringify({
      action: "synchronize",
      number: 1,
      repository: payload.base.repo,
      pull_request: payload,
    });
    const signature = createHmac("sha256", key).update(body).digest("hex");
    const response = await mf.dispatchFetch("https://local.test/github", {
      method: "POST",
      body,
      headers: {
        "content-type": "application/json",
        "x-github-event": "pull_request",
        "x-github-delivery": randomUUID(),
        "x-hub-signature-256": "sha256=" + signature,
      },
    });
    await response.text();
    return response.status;
  }

  async function status() {
    const res = await mf.dispatchFetch("https://local.test/test-status");
    assert.equal(res.status, 200);
    return (await res.json()) as {
      state: string;
      change: Change | null;
    } | null;
  }

  async function settled() {
    const deadline = Date.now() + 10000;
    do {
      const value = await status();
      if (value && value.state !== "pending") return value;
      await delay(20);
    } while (Date.now() < deadline);
    assert.fail("preview did not settle");
  }
  async function current(pr: number) {
    assert.equal(pr, 1);
    const res = await mf.dispatchFetch("https://local.test/test-build");
    assert.equal(res.status, 200);
    return (await res.json()) as BuildRequest | null;
  }

  return { deliver, current, status, settled, dispose: () => mf.dispose() };
}
