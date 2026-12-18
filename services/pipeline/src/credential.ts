import { DurableObject } from "cloudflare:workers";
import { installationToken, type InstallationToken } from "./github-app.ts";

export interface CredentialEnv {
  GITHUB_APP_CLIENT_ID: string;
  GITHUB_ACTIONS_READ?: string;
  GITHUB_INSTALLATION_ID: string;
  GITHUB_REPOSITORY_ID: string;
  GITHUB_APP_PRIVATE_KEY: string;
}

const TOKEN_KEY = "installation-token";
const CURRENT_TTL_MS = 30_000;
const RENEWAL_TTL_MS = 5 * 60_000;

export class Credential extends DurableObject<CredentialEnv> {
  #renewal: Promise<void> | undefined;

  current(): InstallationToken | null {
    const token = this.ctx.storage.kv.get<InstallationToken>(TOKEN_KEY);
    return token !== undefined && token.expiresAt > Date.now() + CURRENT_TTL_MS
      ? token
      : null;
  }

  async refresh(): Promise<void> {
    const token = this.ctx.storage.kv.get<InstallationToken>(TOKEN_KEY);
    if (token !== undefined && token.expiresAt > Date.now() + RENEWAL_TTL_MS)
      return;
    this.#renewal ??= this.#renew();
    return this.#renewal;
  }

  async #renew(): Promise<void> {
    try {
      const token = await installationToken({
        actionsRead: this.env.GITHUB_ACTIONS_READ === "true",
        clientId: this.env.GITHUB_APP_CLIENT_ID,
        installationId: Number(this.env.GITHUB_INSTALLATION_ID),
        repositoryId: Number(this.env.GITHUB_REPOSITORY_ID),
        privateKey: this.env.GITHUB_APP_PRIVATE_KEY,
      });
      if (!token.token.trim() || token.expiresAt <= Date.now() + CURRENT_TTL_MS)
        throw new Error("unusable installation token");
      this.ctx.storage.kv.put(TOKEN_KEY, token);
    } finally {
      this.#renewal = undefined;
    }
  }
}
