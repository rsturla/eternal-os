import { execFileSync } from "node:child_process";
import { checkApprovals } from "../src/approvals.ts";
import { rpmCheck, rpmRepository } from "../src/rpm-workflow.ts";
import { branchAudit, productionSample } from "../src/branch-audit.ts";
import { safeRepository, safeBranch } from "../src/git-contract.ts";
import { sha, requireState } from "../src/evidence.ts";

const [repo, branch, writer, sample] = process.argv.slice(2);
requireState(
  repo &&
    safeRepository(repo) &&
    branch &&
    safeBranch(branch) &&
    writer &&
    /^[a-z0-9-]+$/.test(writer),
  "usage: npm run audit-branch -- OWNER/REPO BRANCH WRITER_APP_SLUG [SAMPLE_SHA]",
);
const ref = "branches/" + encodeURIComponent(branch);
function read(path: string, paged = false) {
  const response = execFileSync(
    "gh",
    [
      "api",
      "--hostname",
      "github.com",
      "--method",
      "GET",
      ...(paged ? ["--paginate", "--slurp"] : []),
      "repos/" + repo + "/" + path,
    ],
    { encoding: "utf8", timeout: 30000 },
  );
  return JSON.parse(response);
}
const head = read(ref);
requireState(
  head.name === branch && typeof head.protected === "boolean",
  "unexpected branch response",
);
const commit = sha.parse(sample ?? head.commit.sha);
const production = repo === "rsturla/eternal-os" && branch === "main";
const candidate = production
  ? productionSample(
      commit,
      read("commits/" + commit + "/pulls?per_page=100", true).flat(),
      read("commits/" + commit + "/statuses?per_page=100", true).flat(),
    )
  : null;
const evidence = candidate
  ? await checkApprovals(
      {
        repository: repo,
        branch,
        repositoryId: rpmRepository,
        requiredApprovals: 0,
        requiredChecks: [
          ...["Commits", "Lint / Lint", "RPM freshness"].map((name) => ({
            name,
            appId: rpmCheck.appId,
          })),
          rpmCheck,
        ],
        token: execFileSync(
          "gh",
          ["auth", "token", "--hostname", "github.com"],
          { encoding: "utf8" },
        ).trim(),
      },
      [candidate],
      Date.now() + 15000,
      fetch,
      "confirmation",
    )
  : undefined;
const gaps = branchAudit(
  head.protected ? read(ref + "/protection") : null,
  read("rules/" + ref, true).flat(),
  read("commits/" + commit + "/check-runs?per_page=100", true).flatMap(
    (page: { check_runs: unknown[] }) => page.check_runs,
  ),
  writer,
  production,
  evidence,
);
console.log(
  JSON.stringify(
    { repo, branch, commit, writer, candidate, evidence, gaps },
    null,
    2,
  ),
);
if (gaps.length) process.exitCode = 1;
