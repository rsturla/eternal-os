import assert from "node:assert/strict";
import { sha, positiveInteger, digest, requireState } from "../src/evidence.ts";
import { safeBranch } from "../src/git-contract.ts";

export function required(name: string) {
  const value = process.env[name];
  assert.ok(value, "Missing " + name);
  return value;
}
export function previewPins() {
  const expected = {
    pr: positiveInteger.parse(Number(required("SANDBOX_PR"))),
    parent: sha.parse(required("SANDBOX_PARENT")),
    head: sha.parse(required("SANDBOX_HEAD")),
    policy: digest.parse(required("POLICY")),
  };
  const fixture = sha.parse(required("FIXTURE_COMMIT"));

  const repositoryId = required("GITHUB_REPOSITORY_ID");
  const branch = required("GITHUB_BRANCH");
  requireState(
    /^[1-9][0-9]*$/.test(repositoryId) && safeBranch(branch),
    "invalid repository or branch",
  );
  return { repositoryId, branch, fixture, change: expected };
}
