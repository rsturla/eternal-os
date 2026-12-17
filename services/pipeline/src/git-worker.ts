import { z } from "zod";
import {
  gitHttpOrigin,
  maxGitBodyBytes,
  gitOrigin,
  safeBranch,
  safeRepository,
} from "./git-contract.ts";
import { gitService, type Git } from "./git-handler.ts";
import { GraphqlGit } from "./graphql-git.ts";
import { checkApprovals, type RequiredCheck } from "./approvals.ts";

const routes = new Set(
  ["/read", "/verify", "/push"].map((path) => gitHttpOrigin + path),
);
const checks = z.array(
  z.strictObject({
    name: z.string().trim().min(1),
    appId: z.int().positive().nullable(),
  }),
);
const environment = z.object({
  GIT_SECRET: z.string().regex(/^[0-9a-f]{64}$/),
  GITHUB_REPOSITORY: z.string().refine(safeRepository),
  GITHUB_BRANCH: z.string().refine(safeBranch),
  GITHUB_REPOSITORY_NODE_ID: z.string().trim().min(1),
  GITHUB_INSTALLATION_TOKEN: z.string().trim().min(1),
  GITHUB_INSTALLATION_TOKEN_EXPIRES_AT: z.coerce.number().int().positive(),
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
  return {
    ...value,
    requiredChecks: checks.parse(
      JSON.parse(value.REQUIRED_CHECKS),
    ) as readonly RequiredCheck[],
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
) {
  const config = parseGitWorkerConfig(env);
  const git = makeGit(
    {
      repositoryId: config.GITHUB_REPOSITORY_NODE_ID,
      branch: config.GITHUB_BRANCH,
      token: config.GITHUB_INSTALLATION_TOKEN,
      expiresAt: config.GITHUB_INSTALLATION_TOKEN_EXPIRES_AT,
    },
    request,
  );
  const handler = gitService(git, async (heads, sendBefore, phase) => {
    if (!(config.GITHUB_INSTALLATION_TOKEN_EXPIRES_AT > sendBefore))
      return "unavailable";
    return checkApprovals(
      {
        repository: config.GITHUB_REPOSITORY,
        repositoryId: config.GITHUB_REPOSITORY_NODE_ID,
        branch: config.GITHUB_BRANCH,
        token: config.GITHUB_INSTALLATION_TOKEN,
        requiredChecks: config.requiredChecks,
      },
      heads,
      sendBefore,
      request,
      phase,
    );
  });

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

// Scope cached handlers to the exact bindings, including the token expiry.
const handlers = new WeakMap<GitWorkerEnv, ReturnType<typeof gitWorker>>();
export default {
  async fetch(request: Request, env: GitWorkerEnv): Promise<Response> {
    let handle = handlers.get(env);
    if (!handle) {
      handle = gitWorker(env);
      handlers.set(env, handle);
    }
    return handle(request);
  },
};
