import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import type { Change } from "../src/one-change.ts";
import { fetchPreview, type Source } from "./fetch-preview.ts";
import { verifyReleaseChange } from "./release-change.ts";
import { buildRpm } from "./local-rpm.ts";

export async function buildReleasePreview(
  dir: string,
  source: Source,
  change: Change,
  trusted: { repo: string; commit: string },
) {
  const repo = join(dir, "candidate.git");
  const work = join(dir, "package");
  await mkdir(repo);
  fetchPreview(repo, source, change);
  verifyReleaseChange(
    repo,
    change.parent,
    change.head,
    trusted.repo,
    trusted.commit,
  );
  // Keep the Git object store outside the only writable build mount.
  await mkdir(work);
  return buildRpm(repo, change.head, work, trusted);
}
