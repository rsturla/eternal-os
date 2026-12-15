import { z } from "zod";
import type { Bindings } from "../env";
import { headers, installationToken } from "./client";

// Only the hosted fixture uses this verifier. A successful run alone is
// insufficient because GitHub can report success with the job skipped.
export async function inspectFixture(
  env: Bindings,
  run: string,
  sha: string,
  assignment: string,
) {
  if (
    !/^[1-9][0-9]*$/.test(run) ||
    !Number.isSafeInteger(Number(run)) ||
    !/^[0-9a-f]{40}$/.test(sha)
  )
    throw new Error("Invalid fixture identity");
  const token = await installationToken(env, "inspect");
  if (!token) throw new Error("Missing Actions installation");
  const root = `https://api.github.com/repos/${env.REPOSITORY}/actions/runs/${run}`;
  const options = {
    headers: { ...headers, Authorization: "Bearer " + token },
    redirect: "manual" as const,
    signal: AbortSignal.timeout(5000),
  };
  const response = await fetch(root, options);
  if (!response.ok) throw new Error("Cannot read fixture run");
  const repo = z.object({ id: z.literal(Number(env.REPOSITORY_ID)) });
  const common = { head_sha: z.literal(sha), run_attempt: z.literal(1) };
  const metadata = z
    .object({
      ...common,
      id: z.literal(Number(run)),
      event: z.literal("workflow_dispatch"),
      repository: repo,
      head_repository: repo,
      head_branch: z.literal("build-infrastructure"),
      path: z.literal(".github/workflows/coordinator.yml"),
      actor: z.object({ login: z.literal("eternal-os-build-staging[bot]") }),
      triggering_actor: z.object({
        login: z.literal("eternal-os-build-staging[bot]"),
      }),
      status: z.string(),
      conclusion: z.string().nullable(),
    })
    .safeParse(await response.json());
  if (!metadata.success) return "invalid";
  if (metadata.data.status !== "completed") return "pending";
  if (metadata.data.conclusion !== "success") return "failed";
  const jobs = await fetch(root + "/attempts/1/jobs?per_page=100", options);
  if (!jobs.ok) throw new Error("Cannot read fixture jobs");
  const listing = z
    .object({
      total_count: z.int().positive(),
      jobs: z.array(z.object({ name: z.string() }).passthrough()),
    })
    .parse(await jobs.json());
  if (listing.total_count !== listing.jobs.length) return "invalid";
  const matches = listing.jobs.filter(
    (job) => job.name === "Fixture " + assignment,
  );
  const expected = z.object({
    ...common,
    run_id: z.literal(Number(run)),
    status: z.literal("completed"),
    conclusion: z.literal("success"),
  });
  return matches.length === 1 && expected.safeParse(matches[0]).success
    ? "verified"
    : "invalid";
}
