import { createRemoteJWKSet, jwtVerify, type JWTVerifyGetKey } from "jose";
import { z } from "zod";
import type { Bindings } from "../env";

const issuer = "https://token.actions.githubusercontent.com";
const githubKeys = createRemoteJWKSet(new URL("/.well-known/jwks", issuer), {
  timeoutDuration: 3000,
});
const ref = "refs/heads/build-infrastructure";
const workflow = ".github/workflows/coordinator.yml";

export function bearerToken(request: Request) {
  return request.headers.get("authorization")?.match(/^Bearer ([\w.-]+)$/)?.[1];
}

type RunnerTarget =
  | string
  | { dispatch: string }
  | { acceptance: "offer" | "claim"; assignment: string };

export async function verifyRunner(
  jwt: string,
  env: Bindings,
  sha: string,
  target: RunnerTarget,
  keys: JWTVerifyGetKey = githubKeys,
): Promise<string> {
  const dispatch = typeof target !== "string";
  const acceptance = dispatch && "acceptance" in target;
  const signer = acceptance && target.acceptance === "offer";
  const audience = !dispatch
    ? target
    : acceptance
      ? `acceptance:${target.acceptance}:${target.assignment}`
      : "fixture:" + target.dispatch;
  const path = acceptance
    ? ".github/workflows/acceptance-storage.yml"
    : workflow;
  const subject = signer ? "environment:acceptance-staging" : `ref:${ref}`;
  const { payload } = await jwtVerify(jwt, keys, {
    issuer,
    audience: `urn:eternal:staging:${audience}`,
    algorithms: ["RS256"],
    requiredClaims: ["exp", "iat", "nbf", "jti", "sub"],
    maxTokenAge: "5m",
  });
  const [owner, name] = env.REPOSITORY.split("/");
  const immutable = `${owner}@${env.OWNER_ID}/${name}@${env.REPOSITORY_ID}`;
  const claims = z
    .object({
      sub: z.enum([
        `repo:${env.REPOSITORY}:${subject}`,
        `repo:${immutable}:${subject}`,
      ]),
      environment: signer
        ? z.literal("acceptance-staging")
        : z.undefined().optional(),
      repository: z.literal(env.REPOSITORY),
      repository_id: z.literal(env.REPOSITORY_ID),
      repository_owner_id: z.literal(env.OWNER_ID),
      ref: z.literal(ref),
      sha: z.literal(sha),
      workflow_ref: z.literal(`${env.REPOSITORY}/${path}@${ref}`),
      workflow_sha: z.literal(sha),
      event_name: z.literal(dispatch ? "workflow_dispatch" : "push"),
      runner_environment: z.literal("github-hosted"),
      run_id: z.string().regex(/^[1-9][0-9]*$/),
      run_attempt: z.literal("1"),
    })
    .parse(payload);
  return claims.run_id;
}
