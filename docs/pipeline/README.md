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

## What if 10,000 images share a base?

Pin the base digest once. Each image references that pin and locks its own
dependencies. A security update changes **one pin in one PR**. The coordinator
shows reviewers the affected images and schedules builds for both platforms.
The release switches once, after all required images pass.

| Bottleneck | From day one |
| --- | --- |
| Merge queue | Prepare builds in parallel. Reuse verified results and test the combined batch before landing. |
| Shared dependencies | Run large rebuilds outside the ready queue. Reserve workers for unrelated changes on each platform. |
| GitHub | Group bot updates before opening PRs. Report one summary per PR and keep task details in the coordinator. |
| Storage and transfers | Share layers by digest. Fetch only missing bytes and protect active snapshots from deletion. |
| Planning | Index consumers of each input. Follow affected dependencies without scanning every image. |

Make this update a [launch test](implementation.md#launch-criteria). Start with
one batch at a time. Add speculative validation only if measurements justify it.

## What happens on failure?

- **A batch fails.** Keep main unchanged. Split the batch and retest.
- **Evidence is missing or stale.** Block the merge. Never promote a fork's
  preview build or give a build script signing credentials.
- **Publication fails.** Keep serving the previous release and retry.
- **A defect escapes.** Pause merges and releases, restore the last good
  release and put a reviewed repair through the same checks.

See the [implementation and load tests](implementation.md) or the
[research and model reviews](evidence.md).
