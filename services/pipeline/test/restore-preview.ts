// Both operations require only read access. Only a rebuild needs GitHub.
import { join } from "node:path";
import { receiptKey } from "../src/build-receipt.ts";
import { r2Builds } from "../src/r2-builds.ts";
import { previewPins, required } from "./preview-pins.ts";
import { releaseStore } from "./release-store.ts";

const store = releaseStore(required("PREVIEW_STORE"), previewPins(), {
  replicas: r2Builds(process.env),
  receiptKey: await receiptKey(required("PREVIEW_PUBLIC_KEY_FILE"), "public"),
});
const verify = process.argv[2] === "verify-preview";
const result = verify
  ? await store.rebuild(
      {
        repository: required("GITHUB_REPOSITORY"),
        token: required("GITHUB_READ_TOKEN"),
      },
      join(import.meta.dirname, "../../.."),
      process.env.PREVIEW_SNAPSHOT,
    )
  : await store.restore(process.env.PREVIEW_SNAPSHOT);
console.log(
  JSON.stringify({
    event: verify ? "preview-verified" : "preview-restored",
    ...result,
  }),
);
