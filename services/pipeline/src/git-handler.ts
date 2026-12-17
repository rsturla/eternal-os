import { gitOrigin, pushRequest, verifyRequest } from "./git-contract.ts";
import type { Candidate } from "./evidence.ts";
import type { Approvals, Phase } from "./approvals.ts";
import type { Git } from "./git-contract.ts";

const confirmationTimeoutMs = 5000;

type Check = (
  heads: Candidate["heads"],
  sendBefore: number,
  phase: Phase,
) => Promise<Approvals>;

// Only expose this handler through an authenticated private transport.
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

export type { Git } from "./git-contract.ts";
