import type { Approvals } from "../src/approvals.ts";
import assert from "node:assert/strict";
import { test } from "node:test";
import { branchAudit, productionSample } from "../src/branch-audit.ts";

const base = {
  enforce_admins: { enabled: true },
  allow_deletions: { enabled: false },
  allow_force_pushes: { enabled: false },
  required_pull_request_reviews: {
    required_approving_review_count: 1,
    dismiss_stale_reviews: true,
    require_code_owner_reviews: true,
  },
  restrictions: { users: [], teams: [], apps: [{ slug: "writer" }] },
  required_status_checks: { checks: [{ context: "build", app_id: 42 }] },
};
const runs = [{ name: "build", app: { id: 42 } }];
test("classic branch settings and app identity must both match", () => {
  assert.deepEqual(branchAudit(base, [], runs, "writer"), []);
  assert.deepEqual(
    branchAudit(base, [], [{ name: "build", app: { id: 43 } }], "writer"),
    ["no matching app-owned check run on sample: build"],
  );
  assert.deepEqual(branchAudit(base, [], [], "writer"), [
    "no matching app-owned check run on sample: build",
  ]);
  assert.throws(() => branchAudit({}, [], runs, "writer"));
});
test("exposes conflicting queues, extra writers and missing review protections", () => {
  assert.deepEqual(
    branchAudit(
      {
        ...base,
        restrictions: { ...base.restrictions, teams: [{}] },
        required_pull_request_reviews: null,
      },
      [{ type: "merge_queue" }],
      runs,
      "writer",
    ),
    [
      "GitHub merge queue active",
      "no required approval",
      "stale reviews retained",
      "owner review optional",
      "pushes not restricted to the configured writer",
    ],
  );
  assert.deepEqual(branchAudit(null, [], [], "writer"), [
    "no classic branch protection",
  ]);
});

test("production zero-approval audit still detects policy drift and missing checks", () => {
  const names = ["Commits", "Lint / Lint", "RPM freshness", "RPM transaction"];
  const target = {
    ...base,
    required_pull_request_reviews: {
      required_approving_review_count: 0,
      require_code_owner_reviews: false,
      dismiss_stale_reviews: true,
    },
    required_status_checks: {
      checks: names.map((context) => ({ context, app_id: 15368 })),
    },
  };
  const audit = (evidence: Approvals = "approved") =>
    branchAudit(
      target,
      [],
      names.map((name) => ({ name, app: { id: 15368 } })),
      "writer",
      true,
      evidence,
    );
  assert.deepEqual(audit(), []);
  for (const value of ["unavailable", "rejected", "expired"] as const)
    assert.deepEqual(audit(value), [
      "production workflow evidence not verified",
    ]);
  target.required_status_checks.checks[3]!.app_id = 42;
  assert.ok(audit().includes("missing production checks"));
  target.required_status_checks.checks[3]!.app_id = 15368;
  target.required_status_checks.checks.pop();
  assert.deepEqual(audit(), ["missing production checks"]);
  target.required_pull_request_reviews.required_approving_review_count = 1;
  assert.deepEqual(audit(), [
    "production approval policy changed",
    "missing production checks",
  ]);
});

test("sample discovery requires one exact PR head and the latest RPM workflow URL", () => {
  const head = "a".repeat(40);
  const pull = { number: 12, head: { sha: head }, base: { ref: "main" } };
  const status = {
    context: "RPM transaction",
    target_url: "https://github.com/rsturla/eternal-os/actions/runs/47",
  };
  assert.deepEqual(productionSample(head, [pull], [status]), {
    pr: 12,
    head,
    rpmRun: 47,
  });
  for (const pulls of [
    [],
    [pull, pull],
    [{ ...pull, base: { ref: "other" } }],
    [{ ...pull, head: { sha: "b".repeat(40) } }],
  ])
    assert.equal(productionSample(head, pulls, [status]), null);
  for (const url of [
    null,
    status.target_url + "/jobs/1",
    status.target_url.replace("rsturla", "other"),
  ])
    assert.equal(
      productionSample(head, [pull], [{ ...status, target_url: url }, status]),
      null,
    );
});
