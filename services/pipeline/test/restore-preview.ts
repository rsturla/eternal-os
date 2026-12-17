// Both operations require only read access. Only a rebuild needs GitHub.
import { join } from "node:path";
import { receiptKey } from "../src/build-receipt.ts";
import { r2Builds } from "../src/r2-builds.ts";
import { previewPins, required } from "./preview-pins.ts";
import { readChange } from "../src/pull-request.ts";
import { sandboxPreview } from "../src/sandbox-preview.ts";
import { releaseStore } from "./release-store.ts";

const pins = previewPins();
const store = releaseStore(required("PREVIEW_STORE"), pins, {
  replicas: r2Builds(process.env),
  receiptKey: await receiptKey(required("PREVIEW_PUBLIC_KEY_FILE"), "public"),
});
const action = process.argv[2];
const verify = action === "verify-preview" || action === "stage-preview";
function rebuild() {
  return store.rebuild(
    {
      repository: required("GITHUB_REPOSITORY"),
      token: required("GITHUB_READ_TOKEN"),
    },
    join(import.meta.dirname, "../../.."),
    process.env.PREVIEW_SNAPSHOT,
  );
}

async function verifyCurrent() {
  const github = {
    GITHUB_REPOSITORY: required("GITHUB_REPOSITORY"),
    GITHUB_REPOSITORY_ID: pins.repositoryId,
    GITHUB_BRANCH: pins.branch,
    GITHUB_READ_TOKEN: required("GITHUB_READ_TOKEN"),
    POLICY: pins.change.policy,
  };
  // Only report digests. The verification directory is temporary.
  const run = sandboxPreview(
    pins.change,
    (pr) => readChange(github, pr),
    rebuild,
  );
  return run({ change: pins.change, version: 1 });
}

const result =
  action === "stage-preview"
    ? await verifyCurrent()
    : verify
      ? await rebuild()
      : await store.restore(process.env.PREVIEW_SNAPSHOT);
console.log(
  JSON.stringify({
    event: verify ? "preview-verified" : "preview-restored",
    pr: pins.change.pr,
    head: pins.change.head,
    ...result,
  }),
);
