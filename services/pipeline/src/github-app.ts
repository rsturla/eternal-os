import { createPrivateKey } from "node:crypto";
import { SignJWT } from "jose";

export interface GithubAppConfig {
  clientId: string;
  installationId: number;
  repositoryId: number;
  privateKey: string;
  actionsRead?: boolean;
  readOnly?: boolean;
  rebase?: boolean;
}

const TOKEN_ENDPOINT = "https://api.github.com/app/installations/";

export type InstallationToken = { token: string; expiresAt: number };

export async function installationToken(
  config: GithubAppConfig,
  request: typeof fetch = fetch,
): Promise<InstallationToken> {
  if (
    !Number.isSafeInteger(config.installationId) ||
    config.installationId < 1
  ) {
    throw new Error("invalid installation id");
  }
  if (!Number.isSafeInteger(config.repositoryId) || config.repositoryId < 1) {
    throw new Error("invalid repository id");
  }
  if (config.readOnly && config.rebase)
    throw new Error("incompatible token permissions");
  if (config.clientId === "" || config.privateKey === "") {
    throw new Error("invalid github app credentials");
  }

  const now = Math.floor(Date.now() / 1000);
  const jwt = await new SignJWT()
    .setProtectedHeader({ alg: "RS256", typ: "JWT" })
    .setIssuer(config.clientId)
    .setIssuedAt(now - 60)
    .setExpirationTime(now + 540)
    .sign(createPrivateKey(config.privateKey));
  const response = await request(
    `${TOKEN_ENDPOINT}${config.installationId}/access_tokens`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${jwt}`,
        "User-Agent": "eternal-os-pipeline",
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        repository_ids: [config.repositoryId],
        permissions: config.rebase
          ? { contents: "write", pull_requests: "write" }
          : {
              contents: config.readOnly ? "read" : "write",
              pull_requests: "read",
              checks: "read",
              statuses: "read",
              ...(config.actionsRead === true ? { actions: "read" } : {}),
            },
      }),
      redirect: "manual",
      signal: AbortSignal.timeout(10_000),
    },
  );

  if (!response.ok) {
    throw new Error(
      `github installation token request failed with status ${response.status}`,
    );
  }

  const body: unknown = await response.json().catch(() => null);
  if (
    !body ||
    typeof body !== "object" ||
    !("token" in body) ||
    typeof body.token !== "string" ||
    !body.token
  ) {
    throw new Error("github installation token response had no token");
  }
  const expiresAt =
    "expires_at" in body && typeof body.expires_at === "string"
      ? Date.parse(body.expires_at)
      : NaN;
  if (!(expiresAt > Date.now()))
    throw new Error("invalid installation token expiry");
  return { token: body.token, expiresAt };
}
