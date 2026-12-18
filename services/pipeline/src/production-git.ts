import { WorkerEntrypoint } from "cloudflare:workers";
import { parseGitWorkerConfig, type GitWorkerEnv } from "./git-worker.ts";
import { installationToken } from "./github-app.ts";
import { checkApprovals, githubRpmRun } from "./approvals.ts";
import { requireState } from "./evidence.ts";
import { currentPreparation, statement } from "./prepared-release.ts";
import { verifyRelease } from "./release-evidence.ts";
export { default } from "./git-worker.ts";

import {
  requested,
  selectPrepared,
  refreshBranch,
  type Refresh,
} from "./automatic.ts";
// The writer and signers share this read-only binding. No arbitrary URL,
// raw GitHub response, token or ref mutation crosses the RPC boundary.
export class EvidenceReader extends WorkerEntrypoint<
  GitWorkerEnv & { PREPARATIONS: Pick<Fetcher, "fetch"> }
> {
  async #token() {
    const env = parseGitWorkerConfig(this.env);
    const { token } = await installationToken({
      clientId: env.GITHUB_APP_CLIENT_ID,
      installationId: env.GITHUB_INSTALLATION_ID,
      repositoryId: env.GITHUB_REPOSITORY_ID,
      privateKey: env.GITHUB_APP_PRIVATE_KEY,
      actionsRead: true,
      readOnly: true,
    });
    return token;
  }
  async next(mode: "observe" | "active") {
    requireState(mode === "observe" || mode === "active", "invalid mode");
    const reply = await this.env.PREPARATIONS.fetch(
      "https://preparations.internal/integration",
      { method: "GET", redirect: "manual", signal: AbortSignal.timeout(5000) },
    );
    requireState(reply.ok, "cannot read preparation");
    return selectPrepared(await reply.json(), mode, () => this.#token());
  }
  async check(input: unknown, role: "review" | "verifier", rehearsal = false) {
    const env = parseGitWorkerConfig(this.env);
    const prepared = await currentPreparation(
      input,
      this.env.PREPARATIONS.fetch.bind(this.env.PREPARATIONS),
    );
    const token = await this.#token();
    if (role === "review") {
      const head = prepared.change.heads[0]!;
      requireState(
        (await githubRpmRun(token)(head.pr, head.head)) === head.rpmRun,
        "wrong RPM run",
      );
      if (!rehearsal)
        requireState(
          await requested(token, head.pr, head.head, prepared.change.parent),
          "missing landing request",
        );
      const result = await checkApprovals(
        {
          token,
          repository: env.GITHUB_REPOSITORY,
          repositoryId: env.GITHUB_REPOSITORY_NODE_ID,
          branch: env.GITHUB_BRANCH,
          requiredChecks: env.requiredChecks,
          requiredApprovals: env.REQUIRED_APPROVALS === "0" ? 0 : 1,
        },
        prepared.change.heads,
        Date.now() + 10000,
      );
      requireState(result === "approved", "review unavailable");
    } else {
      requireState(role === "verifier", "invalid role");
      await verifyRelease(prepared, token);
    }
    return statement(prepared);
  }
}

// Only the active writer has this binding. Signers retain read-only evidence access.
export class BranchUpdater extends WorkerEntrypoint<GitWorkerEnv> {
  async refresh(target: Refresh) {
    const env = parseGitWorkerConfig(this.env);
    const { token } = await installationToken({
      clientId: env.GITHUB_APP_CLIENT_ID,
      installationId: env.GITHUB_INSTALLATION_ID,
      repositoryId: env.GITHUB_REPOSITORY_ID,
      privateKey: env.GITHUB_APP_PRIVATE_KEY,
      rebase: true,
    });
    await refreshBranch(target, token);
  }
}
