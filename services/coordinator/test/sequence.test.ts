import test from "node:test";
import assert from "node:assert/strict";
import { validateCaller, type GitHub } from "../src/github.ts";
import { transition } from "../src/sequence.ts";

const first = {
  root: "10",
  caller: "10",
  sha: "a".repeat(40),
  wave: 0,
  phase: "build",
} as const;
const last = { ...first, child: "11" };
const accept = { ...first, caller: "11", wave: 1, phase: "accept" } as const;

test("each confirmed child can advance one wave, ending at acceptance", () => {
  assert.equal(transition(undefined, first), "dispatch");
  assert.equal(transition(last, first), "repeat");
  assert.equal(transition(last, accept), "dispatch");
  assert.equal(
    transition(
      { ...accept, child: "12" },
      { ...accept, caller: "12", wave: 2 },
    ),
    "reject",
  );
});

test("unknown, stale and unconfirmed runs cannot dispatch", () => {
  assert.equal(transition(undefined, accept), "reject");
  assert.equal(transition(first, first), "reject");
  for (const change of [
    { wave: 2 },
    { caller: "12" },
    { sha: "b".repeat(40) },
    { root: "12" },
  ])
    assert.equal(transition(last, { ...accept, ...change }), "reject");
});

test("only the pinned CI workflow and expected reusable job can advance", () => {
  const env: GitHub = {
    REPOSITORY: "org/repo",
    REPOSITORY_ID: "1",
    OWNER_ID: "2",
    APP_ID: "",
    APP_PRIVATE_KEY: "",
    INSTALLATION_ID: "",
  };
  const ref = "refs/heads/build-infrastructure";
  const claims = {
    repository: "org/repo",
    repository_id: "1",
    repository_owner_id: "2",
    ref,
    event_name: "workflow_dispatch",
    runner_environment: "github-hosted",
    run_id: "10",
    run_attempt: "1",
    sha: first.sha,
    workflow_sha: first.sha,
    job_workflow_sha: first.sha,
    workflow_ref: "org/repo/.github/workflows/ci.yml@" + ref,
    job_workflow_ref:
      "org/repo/.github/workflows/_start-transaction.yml@" + ref,
  };
  const body = { root: first.root, wave: first.wave, phase: first.phase };
  assert.deepEqual(validateCaller(env, body, claims), first);
  for (const key of Object.keys(claims))
    assert.throws(() =>
      validateCaller(env, body, { ...claims, [key]: "other" }),
    );
});
