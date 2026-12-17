// Run in a fresh process after the original build directory has been removed.
import assert from "node:assert/strict";
import type { BuildKey } from "../src/build-store.ts";
import { releaseStore } from "./release-store.ts";

const [, , dir, serialized] = process.argv;
assert.ok(dir && serialized);
const inputs: Omit<BuildKey, "tool"> = JSON.parse(serialized);
let reads = 0;
const receipt = await releaseStore(dir, inputs).preview(
  { change: inputs.change, version: 2 },
  async () => {
    reads++;
    return inputs.change;
  },
  async () => assert.fail("unexpected rebuild"),
);
assert.equal(reads, 2);
assert.equal(receipt.reused, true);
process.stdout.write(receipt.snapshot);
