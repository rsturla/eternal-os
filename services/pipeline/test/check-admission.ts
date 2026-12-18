import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { receiptKey } from "../src/build-receipt.ts";
import { runChange } from "../src/one-change.ts";
import { readChange } from "../src/pull-request.ts";
import { r2Builds } from "../src/r2-builds.ts";
import { approvalProbe } from "./approval-probe.ts";
import { stageRpm } from "./local-rpm.ts";
import { previewPins, required } from "./preview-pins.ts";
import { rehearsalRuntime, repositoryFiles } from "./rehearsal-runtime.ts";
import { releaseStore } from "./release-store.ts";

const pins = previewPins();
const { change, branch, repositoryId } = pins;
const repository = required("GITHUB_REPOSITORY");
const nodeId = required("GITHUB_REPOSITORY_NODE_ID");
const token = required("GITHUB_READ_TOKEN");
const current = () =>
  readChange(
    {
      GITHUB_REPOSITORY: repository,
      GITHUB_REPOSITORY_ID: repositoryId,
      GITHUB_BRANCH: branch,
      GITHUB_READ_TOKEN: token,
      POLICY: change.policy,
    },
    change.pr,
  );
assert.deepEqual(await current(), change, "stale PR");
const probe = approvalProbe(token);
const runtime = await rehearsalRuntime(probe.github, {
  repository,
  branch,
  nodeId,
  policy: change.policy,
});
try {
  await runtime.writer.initialize();
  const dir = await mkdtemp(join(tmpdir(), "admission-probe-"));
  try {
    const reader = releaseStore(join(dir, "build"), pins, {
      replicas: r2Builds(process.env),
      receiptKey: await receiptKey(
        required("PREVIEW_PUBLIC_KEY_FILE"),
        "public",
      ),
    });
    const outcome = await runChange(change, {
      writer: runtime.writer,
      validator: runtime.validator,
      sign: runtime.sign,
      build: (candidate) =>
        reader.forCandidate(
          candidate,
          { repository, token },
          join(import.meta.dirname, "../../.."),
        ),
      async prepareRelease(admission, rpm) {
        const destination = join(dir, "repo");
        await stageRpm(rpm, admission.snapshot, destination);
        await runtime.channel.stage(
          admission.attempt,
          admission.snapshot,
          await repositoryFiles(destination),
        );
        assert.deepEqual(
          await current(),
          change,
          "PR changed during verification",
        );
      },
      reconcile: async () => assert.fail("unexpected landing"),
    });
    await runtime.tick();
    assert.equal(outcome, "rejected");
    assert.equal(probe.counts.branches, 1);
    assert.equal(probe.counts.approvals, 1);
    assert.equal(probe.counts.blocked, 0);
    const status = await runtime.writer.status();
    assert.equal(status.base, change.parent);
    assert.equal(status.intent, undefined);
    assert.equal(status.head, undefined);
    assert.deepEqual(
      await runtime.record(change.head),
      await runtime.validator.ready(1),
    );
    const channel = await runtime.channel.status();
    assert.equal(channel.generation, 0);
    assert.equal(channel.current, null);
    assert.equal(channel.pending, null);
    assert.deepEqual(await current(), change);
    console.log(
      JSON.stringify({
        event: "unapproved-release-blocked",
        pr: change.pr,
        outcome,
        generation: channel.generation,
      }),
    );
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
} finally {
  await runtime.dispose();
}
