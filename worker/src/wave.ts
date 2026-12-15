import { z } from "zod";

const digest = z.string().regex(/^[0-9a-f]{64}$/);
const arch = z.enum(["aarch64", "x86_64"]);
const packages = z
  .array(z.string().regex(/^[a-zA-Z0-9_][a-zA-Z0-9_+.-]*$/))
  .min(1)
  .refine((names) => new Set(names).size === names.length, "Repeated source");
const decision = z.discriminatedUnion("action", [
  z.strictObject({ action: z.literal("empty") }),
  z.strictObject({ action: z.literal("seal") }),
  z.strictObject({ action: z.literal("build"), packages, snapshot: digest }),
  z.strictObject({
    action: z.literal("accept"),
    packages,
    repositories: z.partialRecord(arch, digest),
  }),
]);

const wave = z.strictObject({
  schema: z.literal("wave/v1"),
  revision: digest,
  checkpoint: digest,
  wave: z.int().nonnegative(),
  arches: z
    .array(arch)
    .min(1)
    .max(2)
    .refine((values) => new Set(values).size === values.length),
  decision,
});
export type Wave = z.infer<typeof wave>;
type Cursor = Pick<Wave, "revision" | "checkpoint" | "wave">;

// Validate the planner's decision against trusted state. Never derive dependency edges here.
export function readWave(value: unknown, cursor: Cursor): Wave {
  const plan = wave.parse(value);
  if (
    plan.revision !== cursor.revision ||
    plan.checkpoint !== cursor.checkpoint ||
    plan.wave !== cursor.wave
  ) {
    throw new Error("Unexpected transaction checkpoint");
  }
  if (plan.decision.action === "accept") {
    const { repositories } = plan.decision;
    if (
      Object.keys(repositories).length !== plan.arches.length ||
      plan.arches.some((target) => !repositories[target])
    ) {
      throw new Error("Incomplete acceptance repositories");
    }
  }
  return plan;
}
