import { WorkerEntrypoint } from "cloudflare:workers";
import { parseGitWorkerConfig, type GitWorkerEnv } from "./git-worker.ts";
import { installationToken } from "./github-app.ts";
import { checkApprovals, githubRpmRun } from "./approvals.ts";
import { requireState } from "./evidence.ts";
import { currentPreparation, statement } from "./prepared-release.ts";
import { verifyRelease } from "./release-evidence.ts";
export { default } from "./git-worker.ts";

// Only the two private signers get this read-only binding. No arbitrary URL,
// raw GitHub response, token or ref mutation crosses the RPC boundary.
export class EvidenceReader extends WorkerEntrypoint<
  GitWorkerEnv & { PREPARATIONS: Pick<Fetcher, "fetch"> }
> {
  async check(input: unknown, role: "review" | "verifier") {
    const env = parseGitWorkerConfig(this.env);
    const prepared = await currentPreparation(
      input,
      this.env.PREPARATIONS.fetch.bind(this.env.PREPARATIONS),
    );
    const { token } = await installationToken({
      clientId: env.GITHUB_APP_CLIENT_ID,
      installationId: env.GITHUB_INSTALLATION_ID,
      repositoryId: env.GITHUB_REPOSITORY_ID,
      privateKey: env.GITHUB_APP_PRIVATE_KEY,
      actionsRead: true,
      readOnly: true,
    });
    if (role === "review") {
      const head = prepared.change.heads[0]!;
      requireState(
        (await githubRpmRun(token)(head.pr, head.head)) === head.rpmRun,
        "wrong RPM run",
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
