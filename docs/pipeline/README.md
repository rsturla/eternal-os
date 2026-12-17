# Build once, merge in batches, publish later

**Proposal.** Let one external coordinator run the queue. Build PRs in
parallel. Test one batch at a time against the current main branch. Publish
the results separately so a slow registry cannot hold up the next batch.

## From PR to release

### 1. PR — build and test in parallel

When a PR opens or changes, the coordinator finds the affected RPMs, images
and services. Isolated workers reuse verified results for identical inputs
and build and test the rest. They store the artifacts privately with a
record of what produced them. The PR gets one check showing what ran and why.

A documentation change may need only lint. A library update can trigger
builds across all three kinds of target. A failed check keeps the PR out of
the ready queue. Nothing reaches the public release.

### 2. Merge queue — test the combination

The coordinator rebases approved, ready PRs onto the latest main commit.
It resolves dependencies again for the combined tree. For example, suppose
four PRs passed separately.

| PR | What the queue does |
| --- | --- |
| Update OpenSSL | Reuse its verified RPMs if the build inputs still match. |
| Update curl | If curl now builds against different OpenSSL bytes, send it back to the workers to rebuild and retest. |
| Update an unrelated image | Reuse its tested image if all inputs still match. |
| Edit documentation | Carry over the lint result if its inputs still match. |

Independent PRs can proceed while workers rebuild curl. If OpenSSL needs
the curl change to keep the repository usable, keep them together.
Test each final combination for installability and compatibility on both
architectures. If it fails, split the batch and retest before moving main.

Save the exact inputs, artifacts and results as a snapshot in two locations.
Recheck approvals and evidence, then advance main to the tested commit only
if the parent still matches. If main moved, replan against the new parent.

### 3. Main — publish the tested snapshot

The next batch can use the new snapshot immediately. In parallel, the
publisher verifies the landed artifacts, signs RPMs, generates repository
metadata and copies images by digest. It never compiles packages or rebuilds
images. Several batches can ship together if the upgrade path passes.

Test the signed release against the current public version. Verify that all
destinations serve the required files before switching one signed channel
pointer. If publication fails, clients keep using the previous version while
the publisher retries from the same snapshot.

## How images differ from RPMs

Images use the same queue. The unit of promotion is an OCI image index.
It lists the exact image manifest for each platform.

1. **PR.** Resolve the image lock and shared base pin for x86_64 and aarch64.
   Reuse verified layers where inputs match. Build and start each affected
   platform image and test any derived images.
2. **Queue.** Recheck the base and installed RPM digests against the batch.
   A newer RPM in the repository alone does not invalidate a permitted,
   still-available pin. If only the ARM inputs changed, rebuild that variant
   and reuse the verified x86_64 result. Seal the index only when both pass.
3. **Main.** Copy missing layers, manifests and the tested index to the
   release registry. Verify their digests. RPM signing changes file bytes,
   so verify the signed RPM against the tested payload. The OCI index digest
   stays unchanged. Clients select it from the signed release by digest.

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
