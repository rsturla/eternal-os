import type { KeyObject } from "node:crypto";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, join } from "node:path";
import type { BuildReplicas } from "../src/build-replicas.ts";
import { buildStore, type BuildKey } from "../src/build-store.ts";
import { digest, requireState, type Candidate } from "../src/evidence.ts";
import type { BuildResult, Change } from "../src/one-change.ts";
import { sandboxPreview } from "../src/sandbox-preview.ts";
import { buildReleasePreview } from "./pr-rpm.ts";
import type { Source } from "./fetch-preview.ts";
import { acceptRpm, rpmRoot } from "./local-rpm.ts";

// Only the trusted release runner writes this store. It holds no approvals.
export function releaseStore(
  dir: string,
  inputs: Omit<BuildKey, "tool">,
  remote?: { replicas: BuildReplicas; receiptKey: KeyObject },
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
      if (remote) {
        // Retry replication on redelivery even when the local build survived.
        const saved = await load();
        requireState(
          saved && saved.snapshot === receipt.snapshot,
          "missing verified build",
        );
        await remote.replicas.replicate(key, saved, remote.receiptKey);
      }
      return { ...receipt, reused: !pending };
    } finally {
      if (scratch) await rm(scratch, { recursive: true, force: true });
    }
  }

  async function restore(snapshot?: string) {
    requireState(remote, "missing build replicas");
    return remote.replicas.restore(
      key,
      {
        root: expectedRoot,
        ...(snapshot === undefined ? {} : { snapshot: digest.parse(snapshot) }),
      },
      remote.receiptKey,
      dir,
    );
  }

  // Never use a local cache hit as the independent build.
  async function rebuild(
    source: Source,
    trustedRepo: string,
    snapshot?: string,
  ) {
    const saved = await restore(snapshot);
    const scratch = await mkdtemp(join(tmpdir(), "verify-preview-"));
    try {
      const fresh = await buildReleasePreview(scratch, source, change, {
        repo: trustedRepo,
        commit: fixture,
      });
      requireState(
        fresh.root === saved.root &&
          fresh.snapshot === saved.snapshot &&
          basename(fresh.rpm) === basename(saved.rpm) &&
          (await readFile(fresh.rpm)).equals(await readFile(saved.rpm)),
        "independent RPM rebuild mismatch",
      );
      await acceptRpm(join(scratch, "package"), fresh.rpm);
      return saved;
    } finally {
      await rm(scratch, { recursive: true, force: true });
    }
  }

  async function forCandidate(
    candidate: Candidate,
    source: Source,
    trustedRepo: string,
  ) {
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
    return rebuild(source, trustedRepo);
  }
  return { preview, forCandidate, restore, rebuild, load };
}
