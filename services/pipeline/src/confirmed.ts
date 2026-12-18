import { createRemoteJWKSet, jwtVerify } from "jose";
import { z } from "zod";
import type { ReleaseGate } from "./writer.ts";
import { positiveInteger, sha, requireState } from "./evidence.ts";
import { currentPreparation, statement } from "./prepared-release.ts";

const issuer = "https://token.actions.githubusercontent.com";
const keys = createRemoteJWKSet(new URL(issuer + "/.well-known/jwks"));
const workflow = "rsturla/eternal-os/.github/workflows/";
const caller = z
  .object({
    repository_id: z.literal("1449535699"),
    repository_owner_id: z.literal("112133344"),
    repository: z.literal("rsturla/eternal-os"),
    ref: z.literal("refs/heads/main"),
    runner_environment: z.literal("github-hosted"),
    sha,
    workflow_sha: sha,
    event_name: z.enum([
      "push",
      "workflow_dispatch",
      "schedule",
      "workflow_run",
    ]),
    workflow_ref: z.enum([
      workflow + "queue.yml@refs/heads/main",
      workflow + "release.yml@refs/heads/main",
    ]),
  })
  .refine((p) => p.sha === p.workflow_sha);

export const receiptRequest = z.strictObject({
  pr: positiveInteger,
  commit: sha,
});
type Gate = Pick<ReleaseGate, "releaseState" | "eligible">;
export async function confirmed(
  input: z.infer<typeof receiptRequest>,
  gate: Gate,
  request: typeof fetch,
) {
  const state = await gate.releaseState();
  requireState(!state.blocked && state.confirmed, "no confirmed release");
  const data = await gate.eligible(state.confirmed);
  const { root, snapshot, ...candidate } = data;
  requireState(
    candidate.heads[0]?.pr === input.pr &&
      candidate.commits.at(-1) === input.commit,
    "wrong landing",
  );
  const prepared = await currentPreparation(candidate, request);
  const expected = await statement(prepared);
  requireState(
    root === expected.root && snapshot === expected.snapshot,
    "preparation changed",
  );
  return { pr: input.pr, commit: input.commit, ready: prepared.ready };
}
export default {
  async fetch(
    req: Request,
    env: { GATE: Service<ReleaseGate>; PREPARATIONS: Pick<Fetcher, "fetch"> },
  ) {
    if (req.method !== "POST" || new URL(req.url).pathname !== "/confirmed")
      return new Response(null, { status: 404 });
    const token = req.headers
      .get("authorization")
      ?.match(/^Bearer ([\w.-]+)$/)?.[1];
    if (!token || Number(req.headers.get("content-length") ?? Infinity) > 512)
      return new Response(null, { status: 403 });
    const body = await req.arrayBuffer();
    try {
      const digest = await crypto.subtle.digest("SHA-256", body);
      const hash = Array.from(new Uint8Array(digest), (b) =>
        b.toString(16).padStart(2, "0"),
      ).join("");
      const { payload } = await jwtVerify(token, keys, {
        issuer,
        audience: "urn:eternal:confirmed:" + hash,
        algorithms: ["RS256"],
        maxTokenAge: "5m",
        requiredClaims: ["exp", "iat", "nbf", "jti", "sub"],
      });
      caller.parse(payload);
    } catch {
      return new Response(null, { status: 403 });
    }
    try {
      const input = receiptRequest.parse(
        JSON.parse(new TextDecoder().decode(body)),
      );
      return Response.json(
        await confirmed(
          input,
          env.GATE,
          env.PREPARATIONS.fetch.bind(env.PREPARATIONS),
        ),
        {
          headers: { "Cache-Control": "no-store" },
        },
      );
    } catch {
      return new Response(null, { status: 409 });
    }
  },
};
