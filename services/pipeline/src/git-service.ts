import { gitOrigin, pushRequest, verifyRequest } from "./git-contract.ts";
import type { Candidate } from "./evidence.ts";
import { GitCli, type Git } from "./git.ts";
import type { InstallationToken } from "./github-app.ts";
import {
  checkApprovals,
  type Approvals,
  type Phase,
  type RequiredCheck,
} from "./approvals.ts";

const confirmationTimeoutMs = 5000;

type Check = (
  heads: Candidate["heads"],
  sendBefore: number,
  phase: Phase,
) => Promise<Approvals>;

// Bind only to the trusted writer. Never expose this handler as an HTTP server.
export function gitService(git: Git, check: Check) {
  return async (request: Request): Promise<Response> => {
    if (request.method !== "POST") return new Response(null, { status: 405 });
    if (request.url === gitOrigin + "/read")
      return Response.json(await git.read());
    if (request.url === gitOrigin + "/verify") {
      const parsed = verifyRequest.safeParse(
        await request.json().catch(() => null),
      );
      if (!parsed.success) return new Response(null, { status: 400 });
      // This read follows the push. It cannot authorize another write.
      const decision = await check(
        parsed.data.heads,
        Date.now() + confirmationTimeoutMs,
        "confirmation",
      ).catch(() => "unavailable");
      return Response.json(decision);
    }
    if (request.url !== gitOrigin + "/push")
      return new Response(null, { status: 404 });

    const parsed = pushRequest.safeParse(
      await request.json().catch(() => null),
    );
    if (!parsed.success) return new Response(null, { status: 400 });
    const { heads, ...intent } = parsed.data;
    if (Date.now() >= intent.sendBefore) return Response.json("expired");
    const decision = await check(heads, intent.sendBefore, "admission");
    // A slow approval read sent nothing. Retry with fresh evidence checks.
    if (decision === "expired" || Date.now() >= intent.sendBefore)
      return Response.json("unavailable");
    if (decision !== "approved") return Response.json(decision);
    // Do not convert a transport exception into a definite rejection.
    const result = await git.push(intent);
    return Response.json(result === "expired" ? "unavailable" : result);
  };
}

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
