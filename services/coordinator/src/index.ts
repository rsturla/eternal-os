import { DurableObject } from "cloudflare:workers";
import {
  authenticate,
  integrationUpdate,
  dispatch,
  DispatchError,
  type GitHub,
  type Step,
} from "./github.ts";
import { transition, type Cursor } from "./sequence.ts";

interface Bindings extends GitHub {
  INTEGRATION_BRANCH: string;
  DELIVERIES: DurableObjectNamespace<Deliveries>;
}

export class Deliveries extends DurableObject<Bindings> {
  integration(update?: Awaited<ReturnType<typeof integrationUpdate>>) {
    return this.ctx.storage.transaction(async (tx) => {
      const current = await tx.get<{
        version: number;
        state: Record<string, unknown>;
      }>("integration");
      if (!update) return current ?? { version: 0, state: null };
      if ((current?.version ?? 0) !== update.version) return null;
      const next = { version: update.version + 1, state: update.state };
      await tx.put("integration", next);
      return next;
    });
  }

  advance(step: Step) {
    return this.ctx.blockConcurrencyWhile(async () => {
      const storage = this.ctx.storage;
      const last = await storage.get<Cursor>("cursor");
      switch (transition(last, step)) {
        case "reject":
          return null;
        case "repeat":
          return last?.child;
        case "dispatch":
          await storage.put("cursor", step);
          const child = await dispatch(this.env, step).catch((error) => ({
            error:
              error instanceof DispatchError
                ? error.message
                : "unconfirmed GitHub dispatch",
          }));
          if (typeof child !== "string") return child;
          await storage.put("cursor", { ...step, child });
          return child;
      }
    });
  }
}

export default {
  async fetch(request: Request, env: Bindings) {
    if (new URL(request.url).pathname === "/integration") {
      const branch = env.INTEGRATION_BRANCH;
      const repo = env.DELIVERIES.getByName(
        "integration:" + env.REPOSITORY_ID + ":" + branch,
      );
      if (request.method === "GET")
        return Response.json(await repo.integration(), {
          headers: { "Cache-Control": "no-store" },
        });
      if (request.method !== "POST") return new Response(null, { status: 405 });
      const update = await integrationUpdate(env, request, branch).catch(
        () => null,
      );
      if (!update) return new Response(null, { status: 403 });
      const saved = await repo.integration(update);
      return saved ? Response.json(saved) : new Response(null, { status: 409 });
    }
    if (env.INTEGRATION_BRANCH === "main")
      return new Response(null, { status: 404 });
    if (request.method !== "POST" || new URL(request.url).pathname !== "/next")
      return new Response(null, { status: 404 });
    const step = await authenticate(env, request).catch(() => null);
    if (!step) return new Response(null, { status: 403 });
    const child = await env.DELIVERIES.getByName("ci:" + step.root).advance(
      step,
    );
    if (!child)
      return new Response("Stale or unconfirmed dispatch", { status: 409 });
    if (typeof child !== "string")
      return new Response(null, {
        status: 502,
        headers: { "X-Dispatch-Error": child.error },
      });
    return Response.json({
      workflow_run_id: child,
      html_url: `https://github.com/${env.REPOSITORY}/actions/runs/${child}`,
    });
  },
} satisfies ExportedHandler<Bindings>;
