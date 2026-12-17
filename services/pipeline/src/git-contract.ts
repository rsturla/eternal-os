import { z } from "zod";
import { proposal, sha } from "./evidence.ts";

export const gitOrigin = "https://git.internal";
export const result = z.enum([
  "accepted",
  "rejected",
  "unknown",
  "expired",
  "unavailable",
]);
export type Result = z.infer<typeof result>;
export const verifyRequest = z.strictObject({ heads: proposal.shape.heads });
export const pushRequest = z.strictObject({
  attempt: z.int().positive(),
  parent: sha,
  tip: sha,
  sendBefore: z.int().positive(),
  heads: proposal.shape.heads,
});

export type Send = z.infer<typeof pushRequest>;
export type Intent = Omit<Send, "heads">;
