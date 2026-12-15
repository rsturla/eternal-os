import { expect, it } from "vitest";
import fixture from "../../../tests/fixtures/wave.json";
import { readWave } from "../src/wave";

it("uses the sources selected by the Python planner", () => {
  expect(readWave(fixture, fixture).decision).toEqual({
    action: "build",
    packages: ["lib", "tool"],
    snapshot: "b".repeat(64),
  });
});

it("rejects stale cursors, altered formats and ambiguous scheduling instructions", () => {
  for (const change of [
    { wave: 1 },
    { revision: "e".repeat(64) },
    { checkpoint: "f".repeat(64) },
    { schema: "wave/v2" },
    { arches: ["aarch64", "aarch64"] },
    { decision: { ...fixture.decision, packages: ["lib", "lib"] } },
    { decision: { ...fixture.decision, packages: [".."] } },
    { decision: { ...fixture.decision, snapshot: undefined } },
    {
      decision: {
        action: "accept",
        packages: ["lib"],
        repositories: { aarch64: "c".repeat(64) },
      },
    },
    { decision: { action: "empty", packages: ["lib"] } },
  ]) {
    expect(() => readWave({ ...fixture, ...change }, fixture)).toThrow();
  }
});
