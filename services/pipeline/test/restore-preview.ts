// Read-only artifact retrieval. No GitHub, queue, or signing credentials.
import { r2Builds } from "../src/r2-builds.ts";
import { previewPins, required } from "./preview-pins.ts";
import { releaseStore } from "./release-store.ts";

const store = releaseStore(
  required("PREVIEW_STORE"),
  previewPins(),
  r2Builds(process.env),
);
const restored = await store.restore(required("PREVIEW_SNAPSHOT"));
console.log(JSON.stringify({ event: "preview-restored", ...restored }));
