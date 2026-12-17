# Build once, merge in batches, publish later

**Proposal.** Let one external coordinator run the queue. Build PRs in
parallel. Test one batch at a time against the current main branch. Publish
the results separately so a slow registry cannot hold up the next batch.

## How it works

1. **Build the PR.** Find the affected RPMs, images and services. Workers
   build and test them in isolation. Save the outputs and proof of their inputs.
2. **Merge a batch.** Rebase ready PRs onto main. Recheck dependencies and
   rebuild only what changed. Test the combined result on both architectures.
   Save a complete snapshot before moving main to the tested commit.
3. **Publish a snapshot.** Verify the stored results, sign them and test the
   release. Switch clients to it only when every part is available.

A snapshot lists the exact inputs, artifacts and test results for a batch.
Unchanged files carry over by digest. The next batch uses this snapshot
immediately, even if the public release is still catching up.

## What keeps it fast?

Group related bot updates before opening PRs. Give each image its own lock.
If two images change and one needs a new RPM, only that image and its
dependants need to redo work that used the old RPM.

Keep slow rebuilds out of the ready queue until their artifacts are available.
Start without speculative merges. Measure how many changes each batch can
land per second before adding more machinery.

## What happens on failure?

- **A batch fails.** Keep main unchanged. Split the batch and retest.
- **Evidence is missing or stale.** Block the merge. Never promote a fork's
  preview build or give a build script signing credentials.
- **Publication fails.** Keep serving the previous release and retry.
- **A defect escapes.** Pause merges and releases, restore the last good
  release and put a reviewed repair through the same checks.

See the [implementation and load tests](implementation.md) or the
[research and model reviews](evidence.md).
