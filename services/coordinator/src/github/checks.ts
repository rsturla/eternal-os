import { z } from "zod";
import type { Bindings } from "../env";
import { headers, installationToken } from "./client";
import type { Revision } from "./pull-request";

const name = "Eternal OS staging observer";
const run = z.object({
  id: z.int().positive(),
  app: z.object({ slug: z.string() }),
  head_sha: z.string(),
  external_id: z.string().nullable(),
  conclusion: z.string().nullable(),
  output: z.object({ summary: z.string().nullable() }),
});
const listing = z.object({
  total_count: z.int().nonnegative(),
  check_runs: z.array(run),
});

// A lost POST response is ambiguous. Look for this App's existing report first.
export async function reportObservation(
  env: Bindings,
  revision: Revision,
  tip: string,
  isCurrent: () => boolean,
): Promise<number | undefined> {
  const token = await installationToken(env, "checks");
  if (!token) throw new Error("Missing check installation");
  const root = "https://api.github.com/repos/" + env.REPOSITORY;
  const options = {
    headers: {
      ...headers,
      Authorization: "Bearer " + token,
      "Content-Type": "application/json",
    },
    redirect: "manual" as const,
    signal: AbortSignal.timeout(5000),
  };
  const { number, head, base } = revision;
  const external = `observer:${env.REPOSITORY_ID}:${number}:${head}`;
  const owns = (r: z.infer<typeof run>) =>
    r.app.slug === "eternal-os-build-staging" &&
    r.external_id === external &&
    r.head_sha === head;
  const query = new URLSearchParams({
    check_name: name,
    filter: "all",
    per_page: "100",
  });
  const response = await fetch(
    `${root}/commits/${head}/check-runs?${query}`,
    options,
  );
  if (!response.ok) throw new Error("Cannot list staging reports");
  const { check_runs, total_count } = listing.parse(await response.json());
  const matches = check_runs.filter(owns);
  if (total_count !== check_runs.length || matches.length > 1)
    throw new Error("Ambiguous staging reports");

  const summary =
    `PR #${number} at ${head}\n\nEvent base: ${base}\n\nObserved main: ${tip}\n\n` +
    (base === tip
      ? "The event base matched main."
      : "The base changed. A new plan is needed.") +
    " No packages were built or verified. Existing CI decides merge eligibility.";
  const existing = matches[0];
  const complete = (r: z.infer<typeof run>) =>
    r.conclusion === "neutral" && r.output.summary === summary;
  if (!isCurrent()) return;
  if (existing && complete(existing)) return existing.id;
  const result = await fetch(
    root + "/check-runs" + (existing ? "/" + existing.id : ""),
    {
      ...options,
      method: existing ? "PATCH" : "POST",
      body: JSON.stringify({
        name,
        external_id: external,
        ...(!existing && { head_sha: head }),
        status: "completed",
        conclusion: "neutral",
        output: {
          title: base === tip ? "Revision observed" : "Base changed",
          summary,
        },
      }),
    },
  );
  if (!result.ok) throw new Error("Cannot publish staging report");
  const saved = run.parse(await result.json());
  if (
    !owns(saved) ||
    !complete(saved) ||
    (existing && saved.id !== existing.id)
  )
    throw new Error("Unexpected staging report");
  return saved.id;
}
