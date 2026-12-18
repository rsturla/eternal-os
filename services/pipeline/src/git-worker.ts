import { z } from "zod";
import {
  gitHttpOrigin,
  maxGitBodyBytes,
  gitOrigin,
  safeBranch,
  safeRepository,
} from "./git-contract.ts";
import { gitService, withInstallationToken, type Git } from "./git-handler.ts";
import { GraphqlGit } from "./graphql-git.ts";
import { checkApprovals, type RequiredCheck } from "./approvals.ts";
import { installationToken, type InstallationToken } from "./github-app.ts";

const routes = new Set(
  ["/read", "/verify", "/push"].map((path) => gitHttpOrigin + path),
);
const checks = z.array(
  z.strictObject({
    name: z.string().trim().min(1),
    appId: z.int().positive().nullable(),
    evidence: z.literal("rpm-workflow").optional(),
  }),
);
const positiveId = z
  .string()
  .regex(/^[0-9]+$/)
  .transform(Number)
  .pipe(z.int().positive());
const environment = z.object({
  REQUIRED_APPROVALS: z.enum(["0", "1"]).optional(),
  GITHUB_ACTIONS_READ: z.literal("true").optional(),
  GITHUB_REPOSITORY_NODE_ID: z.string().trim().min(1),
  GITHUB_APP_CLIENT_ID: z.string().trim().min(1),
  GITHUB_INSTALLATION_ID: positiveId,
  GITHUB_REPOSITORY_ID: positiveId,
  GITHUB_APP_PRIVATE_KEY: z.string().trim().min(1),
  GIT_SECRET: z.string().regex(/^[0-9a-f]{64}$/),
  GITHUB_REPOSITORY: z.string().refine(safeRepository),
  GITHUB_BRANCH: z.string().refine(safeBranch),
  REQUIRED_CHECKS: z.string(),
});

export type GitWorkerEnv = z.input<typeof environment>;
type ParsedGitWorkerEnv = z.output<typeof environment> & {
  requiredChecks: readonly RequiredCheck[];
};

function authorized(request: Request, expected: string) {
  const provided = request.headers.get("Authorization");
  if (provided === null) return false;
  const expectedAuthorization = `Bearer ${expected}`;
  if (provided.length !== expectedAuthorization.length) return false;
  let difference = 0;
  for (let i = 0; i < provided.length; i++) {
    difference |= provided.charCodeAt(i) ^ expectedAuthorization.charCodeAt(i);
  }
  return difference === 0;
}

export function parseGitWorkerConfig(env: GitWorkerEnv): ParsedGitWorkerEnv {
  const value = environment.parse(env);
  const requiredChecks = checks.parse(JSON.parse(value.REQUIRED_CHECKS));
  if (
    requiredChecks.some((c) => c.evidence === "rpm-workflow") &&
    value.GITHUB_ACTIONS_READ !== "true"
  )
    throw new Error("RPM workflow checks require Actions read access");
  return {
    ...value,
    requiredChecks,
  };
}

export function gitWorker(
  env: GitWorkerEnv,
  request: typeof fetch = fetch,
  makeGit: (
    credential: {
      repositoryId: string;
      branch: string;
      token: string;
      expiresAt: number;
    },
    request: typeof fetch,
  ) => Git = (credential, request) => new GraphqlGit(credential, request),
  load?: () => Promise<InstallationToken>,
) {
  const config = parseGitWorkerConfig(env);
  const app = {
    actionsRead: config.GITHUB_ACTIONS_READ === "true",
    clientId: config.GITHUB_APP_CLIENT_ID,
    installationId: config.GITHUB_INSTALLATION_ID,
    repositoryId: config.GITHUB_REPOSITORY_ID,
    privateKey: config.GITHUB_APP_PRIVATE_KEY,
  };
  const handler = withInstallationToken(
    load ?? (() => installationToken(app, request)),
    (activeCredential) => {
      const git = makeGit(
        {
          repositoryId: config.GITHUB_REPOSITORY_NODE_ID,
          branch: config.GITHUB_BRANCH,
          token: activeCredential.token,
          expiresAt: activeCredential.expiresAt,
        },
        request,
      );
      return gitService(git, async (heads, sendBefore, phase) => {
        if (!(activeCredential.expiresAt > sendBefore)) return "unavailable";
        return checkApprovals(
          {
            repository: config.GITHUB_REPOSITORY,
            repositoryId: config.GITHUB_REPOSITORY_NODE_ID,
            branch: config.GITHUB_BRANCH,
            token: activeCredential.token,
            requiredChecks: config.requiredChecks,
            requiredApprovals: config.REQUIRED_APPROVALS === "0" ? 0 : 1,
          },
          heads,
          sendBefore,
          request,
          phase,
        );
      });
    },
  );
  return async (incoming: Request): Promise<Response> => {
    if (!authorized(incoming, config.GIT_SECRET))
      return new Response(null, { status: 401 });
    if (incoming.method !== "POST") return new Response(null, { status: 405 });
    if (!routes.has(incoming.url)) return new Response(null, { status: 404 });
    const path = incoming.url.slice(gitHttpOrigin.length);
    const body = new Uint8Array(maxGitBodyBytes);
    let length = 0;
    if (incoming.body) {
      for await (const chunk of incoming.body) {
        if (length + chunk.byteLength > body.length)
          return new Response(null, { status: 413 });
        body.set(chunk, length);
        length += chunk.byteLength;
      }
    }
    return handler(
      new Request(gitOrigin + path, {
        method: "POST",
        body: body.subarray(0, length),
      }),
    );
  };
}

export default {
  fetch(request: Request, env: GitWorkerEnv) {
    return gitWorker(env)(request);
  },
};
