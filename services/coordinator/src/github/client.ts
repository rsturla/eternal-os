import { importPKCS8, SignJWT } from "jose";
import { z } from "zod";
import type { Bindings } from "../env";

export const headers = {
  "User-Agent": "eternal-build-staging",
  Accept: "application/vnd.github+json",
};

const grants = {
  pull_requests: ["pull_requests", "read"],
  checks: ["checks", "write"],
  actions: ["actions", "write"],
  inspect: ["actions", "read"],
} as const;
type Scope = keyof typeof grants;

function installation(scope: Scope) {
  const [name, level] = grants[scope];
  return z.object({
    token: z.string().min(1),
    permissions: z.strictObject({
      [name]: z.literal(level),
      metadata: z.literal("read").optional(),
    }),
  });
}

export async function installationToken(
  env: Bindings,
  scope: Scope,
): Promise<string | undefined> {
  // A partial or revoked installation must never silently fall back to anonymous reads.
  if (!env.APP_ID && !env.APP_PRIVATE_KEY && !env.INSTALLATION_ID) return;
  if (
    !env.APP_ID ||
    !env.APP_PRIVATE_KEY ||
    !env.INSTALLATION_ID ||
    !/^[1-9][0-9]*$/.test(env.INSTALLATION_ID)
  ) {
    throw new Error("Incomplete GitHub App configuration");
  }
  const key = await importPKCS8(env.APP_PRIVATE_KEY, "RS256");
  const now = Math.floor(Date.now() / 1000);
  const jwt = await new SignJWT()
    .setProtectedHeader({ alg: "RS256" })
    .setIssuer(env.APP_ID)
    .setIssuedAt(now - 60)
    .setExpirationTime(now + 300)
    .sign(key);
  const [name, level] = grants[scope];
  const response = await fetch(
    `https://api.github.com/app/installations/${env.INSTALLATION_ID}/access_tokens`,
    {
      method: "POST",
      redirect: "manual",
      signal: AbortSignal.timeout(3000),
      headers: {
        ...headers,
        Authorization: `Bearer ${jwt}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        repository_ids: [Number(env.REPOSITORY_ID)],
        permissions: { [name]: level },
      }),
    },
  );
  if (!response.ok) throw new Error("Cannot authenticate GitHub installation");
  return installation(scope).parse(await response.json()).token;
}

export async function readRevision(env: Bindings, number: number) {
  const token = await installationToken(env, "pull_requests");
  const signal = AbortSignal.timeout(4000);
  function get(path: string) {
    return fetch(`https://api.github.com/repos/${env.REPOSITORY}/${path}`, {
      headers: token
        ? { ...headers, Authorization: `Bearer ${token}` }
        : headers,
      redirect: "manual",
      signal,
    });
  }
  // GitHub's PR base.sha can still point at the commit from the last PR update.
  const [pull, branch] = await Promise.all([
    get(`pulls/${number}`),
    get("git/ref/heads/main"),
  ]);
  return { pull, branch };
}
