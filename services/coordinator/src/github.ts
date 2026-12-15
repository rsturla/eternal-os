import { createRemoteJWKSet, importPKCS8, jwtVerify, SignJWT } from "jose";
import { z } from "zod";

export interface GitHub {
  REPOSITORY: string;
  REPOSITORY_ID: string;
  OWNER_ID: string;
  APP_ID: string;
  APP_PRIVATE_KEY: string;
  INSTALLATION_ID: string;
}

const branch = "build-infrastructure";
const ref = "refs/heads/" + branch;
const issuer = "https://token.actions.githubusercontent.com";
const keys = createRemoteJWKSet(new URL("/.well-known/jwks", issuer));
const run = z.string().regex(/^[1-9][0-9]{0,19}$/);
export const next = z.strictObject({
  root: run,
  phase: z.enum(["build", "accept"]),
  wave: z.int().nonnegative(),
});
export type Step = z.infer<typeof next> & { caller: string; sha: string };

export function validateCaller(
  env: GitHub,
  request: z.infer<typeof next>,
  payload: unknown,
): Step {
  const workflow = (file: string) =>
    `${env.REPOSITORY}/.github/workflows/${file}.yml@${ref}`;
  const { run_id, sha } = z
    .object({
      repository: z.literal(env.REPOSITORY),
      repository_id: z.literal(env.REPOSITORY_ID),
      repository_owner_id: z.literal(env.OWNER_ID),
      ref: z.literal(ref),
      event_name: z.literal("workflow_dispatch"),
      runner_environment: z.literal("github-hosted"),
      run_id: run,
      run_attempt: z.literal("1"),
      sha: z.string().regex(/^[a-f0-9]{40}$/),
      workflow_ref: z.literal(workflow("ci")),
      workflow_sha: z.string(),
      job_workflow_ref: z.string(),
      job_workflow_sha: z.string(),
    })
    .refine(
      (p) =>
        p.sha === p.workflow_sha &&
        p.sha === p.job_workflow_sha &&
        p.job_workflow_ref ===
          workflow(
            p.run_id === request.root ? "_start-transaction" : "_build-wave",
          ),
    )
    .parse(payload);
  return { ...request, caller: run_id, sha };
}

export async function authenticate(env: GitHub, request: Request) {
  const body = next.parse(await request.json());
  const token = request.headers
    .get("authorization")
    ?.match(/^Bearer ([\w.-]+)$/)?.[1];
  if (!token) throw new Error("Missing identity");
  const { payload } = await jwtVerify(token, keys, {
    issuer,
    audience: `urn:eternal:wave:${body.root}:${body.phase}:${body.wave}`,
    algorithms: ["RS256"],
    requiredClaims: ["exp", "iat", "nbf", "jti", "sub"],
    maxTokenAge: "5m",
  });
  return validateCaller(env, body, payload);
}

export class DispatchError extends Error {}

async function post(path: string, token: string, body: unknown) {
  const installation = path.startsWith("app/");
  const stage = installation ? "installation" : "dispatch";
  const response = await fetch("https://api.github.com/" + path, {
    method: "POST",
    redirect: "manual",
    signal: AbortSignal.timeout(8000),
    headers: {
      "User-Agent": "eternal-build-staging",
      "Content-Type": "application/json",
      Accept: "application/vnd.github+json",
      ...(installation ? {} : { "X-GitHub-Api-Version": "2026-03-10" }),
      Authorization: "Bearer " + token,
    },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw new DispatchError(stage + " HTTP " + response.status);
  return response.json();
}

export async function dispatch(env: GitHub, step: Step) {
  if (!env.APP_PRIVATE_KEY || !env.APP_ID || !env.INSTALLATION_ID)
    throw new DispatchError("missing GitHub App configuration");
  const key = await importPKCS8(env.APP_PRIVATE_KEY, "RS256");
  const jwt = await new SignJWT()
    .setProtectedHeader({ alg: "RS256" })
    .setIssuer(env.APP_ID)
    .setIssuedAt(Math.floor(Date.now() / 1000) - 60)
    .setExpirationTime("5m")
    .sign(key);
  const installation = await post(
    `app/installations/${env.INSTALLATION_ID}/access_tokens`,
    jwt,
    {
      repository_ids: [Number(env.REPOSITORY_ID)],
      permissions: { actions: "write" },
    },
  );
  const grant = z
    .object({
      token: z.string().min(1),
      permissions: z.strictObject({
        actions: z.literal("write"),
        metadata: z.literal("read").optional(),
      }),
    })
    .safeParse(installation);
  if (!grant.success) throw new DispatchError("unexpected installation grant");
  const result = await post(
    `repos/${env.REPOSITORY}/actions/workflows/ci.yml/dispatches`,
    grant.data.token,
    {
      ref: branch,
      inputs: {
        phase: step.phase,
        wave: String(step.wave),
        snapshot_run: step.caller,
        source_sha: step.sha,
      },
    },
  );
  return String(
    z.object({ workflow_run_id: z.int().positive() }).parse(result)
      .workflow_run_id,
  );
}

// Only the repository controller may change the integration record. Bind the
// exact update (including its expected revision) to a short-lived Actions JWT.
export async function integrationUpdate(
  env: GitHub,
  request: Request,
  branch: string,
) {
  const bytes = await request.arrayBuffer();
  if (bytes.byteLength > 110000)
    throw new Error("Integration record too large");
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  const hash = Array.from(new Uint8Array(digest), (b) =>
    b.toString(16).padStart(2, "0"),
  ).join("");
  const token = request.headers
    .get("authorization")
    ?.match(/^Bearer ([\w.-]+)$/)?.[1];
  if (!token) throw new Error("Missing identity");
  const { payload } = await jwtVerify(token, keys, {
    issuer,
    audience: "urn:eternal:integration:" + hash,
    algorithms: ["RS256"],
    maxTokenAge: "5m",
    requiredClaims: ["exp", "iat", "nbf", "jti", "sub"],
  });
  const source = "refs/heads/" + branch;
  const workflow = branch === "main" ? "queue" : "coordinator";
  z.object({
    repository: z.literal(env.REPOSITORY),
    repository_id: z.literal(env.REPOSITORY_ID),
    repository_owner_id: z.literal(env.OWNER_ID),
    ref: z.literal(source),
    runner_environment: z.literal("github-hosted"),
    event_name: z.enum([
      "push",
      "schedule",
      "workflow_run",
      "workflow_dispatch",
    ]),
    workflow_ref: z.literal(
      `${env.REPOSITORY}/.github/workflows/${workflow}.yml@${source}`,
    ),
    sha: z.string().regex(/^[a-f0-9]{40}$/),
    workflow_sha: z.string(),
  })
    .refine((p) => p.sha === p.workflow_sha)
    .parse(payload);
  return z
    .strictObject({
      version: z.int().nonnegative(),
      state: z.record(z.string(), z.unknown()),
    })
    .parse(JSON.parse(new TextDecoder().decode(bytes)));
}
