# Build once, merge in batches, publish later

**Proposal.** Let one external coordinator run the queue. Build PRs
and validate batches in parallel from day one. Advance main in order.
Publish separately so a slow registry cannot hold up the next batch.

## Who owns the queue?

Build a small queue for each target branch. GitHub hosts PRs, reviews and
checks. The coordinator groups ready PRs. The validator tests each combined
tree and records its snapshot. One restricted Git writer lands the exact tested
commits. Disable GitHub's merge queue for this branch so there is one writer.
The [trade-off](evidence.md#queue-ownership) is responsibility for enforcing
reviews and recovering interrupted writes.

## Where does it run?

Use four Cloudflare Workers. Give each the permissions its job needs.

| Worker | Responsibility | If it stops |
| --- | --- | --- |
| Coordinator | Receive GitHub events, schedule builds, group PRs and reconcile updates. | New work waits. Already landed releases can still publish. |
| Validator | Check interactions, prepare snapshots and stage signed evidence per batch. | Builds continue. New batches wait for evidence. |
| Git writer | Admit the first ready batch and advance main. Only this Worker can update main. | Builds can finish. Merges wait. |
| Publisher | Verify landed snapshots, request signing and switch the release channel. | Merges continue while storage permits. Clients keep the last release. |

Use SQLite-backed Durable Objects to remember queue order, build progress,
pending updates and release state. The coordinator proposes batches. The
Git writer owns the branch queue so it can check and record the next landing
in one place. The publisher owns a separate object per release channel.

Cloudflare Queues delivers work to consumers that dispatch native builds.
For a 10,000-image rebuild, split progress tracking across objects. Only the
batch verdict and evidence reference reach the branch queue. Keep large
artifacts and dependency graph partitions in R2.

## From PR to release

### 1. PR — build and test in parallel

When a PR opens or changes, the coordinator finds the affected RPMs, images
and services. Isolated workers reuse verified results for identical inputs
and build and test the rest. They store the artifacts privately with a
signed change manifest. It lists changed targets, consumed input digests,
output digests, test results and policy. The PR gets one check showing what
ran and why.

A documentation change may need only lint. A library update can trigger
builds across all three kinds of target. A failed check keeps the PR out of
the ready queue. Nothing reaches the public release.

### 2. Background validation — prepare batches in parallel

Give each candidate its own validator object. Scale concurrency with demand,
available workers and the cost of discarded work. For example, prepare commits
for batch A on main, then prepare B on the proposed tip of A. Workers test
**main + A** and **main + A + B** at the same time.

- If B passes first, it waits. Once A lands exactly as tested, B can land
  without repeating its validation. The coordinator can already start C on B.
- If A fails or changes, discard B's approval to land. Test B again on its
  new parent, reusing only results whose inputs still match.

The coordinator freezes the approved PR heads in each batch.
The validator checks dependencies for the combined tree. For example, suppose
four PRs passed separately.

| PR | What the validator does |
| --- | --- |
| Update OpenSSL | Reuse its verified RPMs if the build inputs still match. |
| Update curl | If curl now builds against different OpenSSL bytes, send it back to the workers to rebuild and retest. |
| Update an unrelated image | Reuse its tested image if all inputs still match. |
| Edit documentation | Carry over the lint result if its inputs still match. |

Independent PRs can proceed while workers rebuild curl. If OpenSSL needs
the curl change to keep the repository usable, keep them together.
Test each final combination for installability and compatibility on both
architectures. If it fails, split the batch and retest before moving main.

The validator stores the snapshot and signed evidence in two locations.
Only a ready batch whose parent is now main enters admission.

### 3. Merge queue — admit a ready batch

The Git writer checks the signatures, expiry, current approvals, policy
and exact parent. It advances main to the tested tip. Builds, dependency
resolution, tests and artifact transfers all finish before admission.

Aim to start the Git update within **500 ms for 95% of batches** and
**one second for 99%**. After two seconds, abandon an unsent attempt and
return it for preparation. If a push may have started, reconcile Git before
trying another. Track time from PR readiness to confirmed landing separately
so a short admission time cannot hide a long wait.

### 4. Main — publish the tested snapshot

The next batch can use the new snapshot immediately. In parallel, the
publisher verifies the landed artifacts, signs RPMs, generates repository
metadata and copies images by digest. It never compiles packages or rebuilds
images. Several batches can ship together if the upgrade path passes.

Test the signed release against the current public version. Verify that all
destinations serve the required files before switching one signed channel
pointer. If publication fails, clients keep using the previous version while
the publisher retries from the same snapshot.

### 5. Main — reconcile routine updates

Suppose an image passes with base v1. While it waits, v2 becomes available.
If the reviewed lock still selects v1 and policy permits it, merge and ship
the tested image. The coordinator compares main with the latest approved
base and opens one follow-up PR for v2. That PR follows the same pipeline.
If v3 arrives before work starts, one update can cover both releases.

This also works for routine RPM and service dependency refreshes. It does
not allow an old build to stand in for a changed lock, source or required
security fix. If the batch already selects v2, the image must match v2.
Recheck eligibility before publication, even if the merge passed earlier.

## How images differ from RPMs

Images use the same queue. The unit of promotion is an OCI image index.
It lists the exact image manifest for each platform.

1. **PR.** Resolve the image lock and shared base pin for x86_64 and aarch64.
   Reuse verified layers where inputs match. Build and start each affected
   platform image and test any derived images.
2. **Background validation.** Recheck the base and installed RPM digests against the batch.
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
| Merge queue | Validate candidates independently. Serialize only the decision and Git update. |
| Shared dependencies | Run large rebuilds outside the ready queue. Reserve workers for unrelated changes on each platform. |
| GitHub | Group bot updates before opening PRs. Report one summary per PR and keep task details in the coordinator. |
| Storage and transfers | Share layers by digest. Fetch only missing bytes and protect active snapshots from deletion. |
| Planning | Index consumers of each input. Follow affected dependencies without scanning every image. |

Make this update a [launch test](implementation.md#launch-criteria). Measure how
many changes actually land while the rebuild runs.

## What happens on failure?

- **A batch fails.** Keep main unchanged. Split the batch and retest.
- **Evidence is missing or stale.** Block the merge. Never promote a fork's
  preview build or give a build script signing credentials.
- **Publication fails.** Keep serving the previous release and retry.
- **A defect escapes.** Pause merges and releases, restore the last good
  release and put a reviewed repair through the same checks.

See the [implementation and load tests](implementation.md) or the
[research and model reviews](evidence.md).
