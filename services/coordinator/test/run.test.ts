import { env } from "cloudflare:workers";
import { afterEach, expect, it, vi } from "vitest";
import { inspectFixture } from "../src/github/run";
import { installationToken } from "../src/github/client";

vi.mock(import("../src/github/client"), async (original) => ({
  ...(await original()),
  installationToken: vi.fn(async () => "temporary"),
}));
const bindings = { ...env, WEBHOOK_SECRET: "local" };
const repository = { id: Number(env.REPOSITORY_ID) };
const assignment = "b".repeat(64);
const sha = "a".repeat(40);
const common = {
  head_sha: sha,
  run_attempt: 1,
  status: "completed",
  conclusion: "success",
};
const run = {
  ...common,
  id: 42,
  event: "workflow_dispatch",
  repository,
  head_repository: repository,
  head_branch: "build-infrastructure",
  path: ".github/workflows/coordinator.yml",
  actor: { login: "eternal-os-build-staging[bot]" },
  triggering_actor: { login: "eternal-os-build-staging[bot]" },
};
const job = { ...common, run_id: 42, name: "Fixture " + assignment };
const inspect = (
  change = {},
  jobs: unknown[] = [job],
  total_count = jobs.length,
) => {
  vi.stubGlobal(
    "fetch",
    vi
      .fn()
      .mockResolvedValueOnce(Response.json({ ...run, ...change }))
      .mockResolvedValueOnce(Response.json({ jobs, total_count })),
  );
  return inspectFixture(bindings, "42", sha, assignment);
};
afterEach(() => {
  vi.unstubAllGlobals();
});
it("requires a successful fixture claim job with a matching trusted run", async () => {
  expect(await inspect()).toBe("verified");
  expect(installationToken).toHaveBeenCalledWith(bindings, "inspect");
  expect(await inspect({ status: "queued", conclusion: null })).toBe("pending");
  expect(await inspect({ conclusion: "cancelled" })).toBe("failed");
  for (const change of [
    { head_sha: "b".repeat(40) },
    { run_attempt: 2 },
    { event: "push" },
    { actor: { login: "someone" } },
    { triggering_actor: { login: "someone" } },
    { head_repository: { id: 1 } },
    { path: "other.yml" },
  ]) {
    expect(await inspect(change)).toBe("invalid");
  }
  for (const change of [
    { run_id: 99 },
    { run_attempt: 2 },
    { name: "other" },
    { conclusion: "skipped" },
    { head_sha: "b".repeat(40) },
  ]) {
    expect(await inspect({}, [{ ...job, ...change }])).toBe("invalid");
  }
  expect(await inspect({}, [job, job])).toBe("invalid");
  expect(await inspect({}, [job], 2)).toBe("invalid");
});
