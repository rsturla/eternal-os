import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { BuildReplicas } from "../src/build-replicas.ts";
import { buildStore, type BuildKey } from "../src/build-store.ts";
import { digest, requireState, type Candidate } from "../src/evidence.ts";
import type { BuildResult, Change } from "../src/one-change.ts";
import { sandboxPreview } from "../src/sandbox-preview.ts";
import { rpmRoot } from "./local-rpm.ts";

// Only the trusted release runner writes this store. It holds no approvals.
export function releaseStore(
  dir: string,
  inputs: Omit<BuildKey, "tool">,
  replicas?: BuildReplicas,
) {
  const store = buildStore(dir);
  requireState(process.env.RPMX_SHA256, "missing pinned rpmx digest");
  const key = { ...inputs, tool: digest.parse(process.env.RPMX_SHA256) };
  const { change, fixture } = key;
  const expectedRoot = rpmRoot(change.head, fixture);
  async function load() {
    const result = await store.load(key);
    if (result)
      requireState(result.root === expectedRoot, "wrong build inputs");
    return result;
  }

  async function preview(
    message: unknown,
    read: (pr: number) => Promise<Change | null>,
    build: (work: string) => Promise<BuildResult>,
  ) {
    let scratch: string | undefined;
    let pending: BuildResult | undefined;
    const run = sandboxPreview(change, read, async () => {
      const hit = await load();
      if (hit) return hit;
      scratch = await mkdtemp(join(tmpdir(), "release-preview-"));
      pending = await build(scratch);
      requireState(pending.root === expectedRoot, "wrong build inputs");
      return pending;
    });
    try {
      const receipt = await run(message);
      // Only commit new results after the second authoritative PR read.
      if (pending) await store.save(key, pending);
      if (replicas) {
        // Retry replication on redelivery even when the local build survived.
        const saved = await load();
        requireState(
          saved && saved.snapshot === receipt.snapshot,
          "missing verified build",
        );
        await replicas.replicate(key, saved);
      }
      return { ...receipt, reused: !pending };
    } finally {
      if (scratch) await rm(scratch, { recursive: true, force: true });
    }
  }

  async function restore(snapshot: string) {
    requireState(replicas, "missing build replicas");
    return replicas.restore(
      key,
      { root: expectedRoot, snapshot: digest.parse(snapshot) },
      dir,
    );
  }

  // This replaces only the build callback. Each admission still signs and
  // verifies the current attempt, even after a runner restart.
  async function forCandidate(candidate: Candidate, snapshot?: string) {
    requireState(
      candidate.policy === change.policy &&
        candidate.parent === change.parent &&
        candidate.commits.length === 1 &&
        candidate.commits[0] === change.head &&
        candidate.heads.length === 1 &&
        candidate.heads[0]?.pr === change.pr &&
        candidate.heads[0]?.head === change.head,
      "candidate does not match preview",
    );
    if (replicas) {
      requireState(snapshot, "missing preview digest");
      return restore(snapshot);
    }
    const result = await load();
    requireState(
      result && (!snapshot || result.snapshot === snapshot),
      "missing verified build",
    );
    return result;
  }
  return { preview, forCandidate, restore };
}
