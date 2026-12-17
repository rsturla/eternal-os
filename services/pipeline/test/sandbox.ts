// Single-use staging probe. PR builds require an exact release bump.
import { createPublicKey } from "node:crypto";
import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { previewPins, required } from "./preview-pins.ts";
import { readChange, validateTarget } from "../src/pull-request.ts";
import { pullPreview } from "../src/pull-preview.ts";
import { sandboxPreview } from "../src/sandbox-preview.ts";
import { receiptKey } from "../src/build-receipt.ts";
import { r2Builds } from "../src/r2-builds.ts";
import { releaseStore } from "./release-store.ts";
import { buildReleasePreview } from "./pr-rpm.ts";
import { buildRpm } from "./local-rpm.ts";

const pins = previewPins();
const { change: expected, fixture } = pins;
const github = {
  GITHUB_REPOSITORY: required("GITHUB_REPOSITORY"),
  GITHUB_REPOSITORY_ID: required("GITHUB_REPOSITORY_ID"),
  GITHUB_BRANCH: required("GITHUB_BRANCH"),
  GITHUB_READ_TOKEN: required("GITHUB_READ_TOKEN"),
  POLICY: required("POLICY"),
};
validateTarget(github);
const mode = process.env.SANDBOX_MODE ?? "fixture";
assert.ok(mode === "fixture" || mode === "release");
const queue = {
  account: required("CLOUDFLARE_ACCOUNT_ID"),
  queue: required("PREVIEW_QUEUE_ID"),
  token: required("CLOUDFLARE_API_TOKEN"),
};

const repo = join(import.meta.dirname, "../../..");
const read = (pr: number) => readChange(github, pr);
const replicas = Object.keys(process.env).some((name) =>
  name.startsWith("PREVIEW_R2_"),
)
  ? r2Builds(process.env)
  : undefined;
assert.ok(!replicas || mode === "release", "R2 requires release mode");
const remote = replicas
  ? {
      replicas,
      receiptKey: await receiptKey(
        required("PREVIEW_SIGNING_KEY_FILE"),
        "private",
      ),
    }
  : undefined;
if (process.argv[2] === "stage-preview") {
  assert.ok(remote, "staging requires R2 replication");
  const pinned = await receiptKey(
    required("PREVIEW_PUBLIC_KEY_FILE"),
    "public",
  );
  assert.ok(
    createPublicKey(remote.receiptKey).equals(pinned),
    "receipt key mismatch",
  );
}
const releases =
  mode === "release"
    ? releaseStore(required("PREVIEW_STORE"), pins, remote)
    : null;
const fixtureRun = sandboxPreview(expected, read, async () => {
  const work = await mkdtemp(join(tmpdir(), "sandbox-rpm-"));
  try {
    return await buildRpm(repo, fixture, work);
  } finally {
    await rm(work, { recursive: true, force: true });
  }
});

const deadline = Date.now() + 120000;
while (true) {
  const consumed = await pullPreview(queue, async (message) => {
    const receipt = releases
      ? await releases.preview(message, read, (work) =>
          buildReleasePreview(
            work,
            {
              repository: github.GITHUB_REPOSITORY,
              token: github.GITHUB_READ_TOKEN,
            },
            expected,
            { repo, commit: fixture },
          ),
        )
      : await fixtureRun(message);
    console.log(
      JSON.stringify({
        event: "sandbox-build",
        mode,
        pr: expected.pr,
        head: expected.head,
        fixture,
        replicated: !!replicas,
        ...receipt,
      }),
    );
  });
  if (consumed) break;
  if (Date.now() >= deadline)
    throw new Error("No preview received within two minutes");
  await delay(2000);
}
console.log("Cloudflare accepted the sandbox acknowledgement request");
