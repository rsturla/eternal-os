import { z } from "zod";
import { proposal, sha } from "./evidence.ts";

export const gitHttpOrigin = "http://git.internal";
export const maxGitBodyBytes = 16 * 1024;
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

export interface Git {
  read(): Promise<string>;
  push(intent: Intent): Promise<Result>;
}

// Accept a conservative subset of Git branch names.
export function safeBranch(branch: string) {
  return branch
    .split("/")
    .every(
      (part) =>
        /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(part) &&
        !part.includes("..") &&
        !part.endsWith(".") &&
        !part.endsWith(".lock"),
    );
}

// Accept exactly one trusted owner/name pair. The fixed URL below cannot
// redirect to another host, carry user info, or change the path.
export function safeRepository(repository: string) {
  const parts = repository.split("/");
  return (
    parts.length === 2 &&
    parts.every(
      (part) =>
        /^[A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]$/.test(part) &&
        !part.includes(".."),
    )
  );
}
