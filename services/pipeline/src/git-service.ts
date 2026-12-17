import { GitCli } from "./git.ts";
import type { InstallationToken } from "./github-app.ts";
import { gitService } from "./git-handler.ts";
export { gitService, type Git } from "./git-handler.ts";
import { checkApprovals, type RequiredCheck } from "./approvals.ts";

export function githubService(
  target: {
    gitDir: string;
    branch: string;
    repository: string;
    requiredChecks: readonly RequiredCheck[];
  },
  credential: InstallationToken,
) {
  const { gitDir, branch, repository } = target;
  const requiredChecks = target.requiredChecks.map((check) => ({ ...check }));
  const github = { repository, ...credential };
  const git = new GitCli({ gitDir, branch, github });
  return gitService(git, async (heads, sendBefore, phase) => {
    if (!(github.expiresAt > sendBefore)) return "unavailable";
    return checkApprovals(
      { repository, branch, requiredChecks, token: github.token },
      heads,
      sendBefore,
      fetch,
      phase,
    );
  });
}
