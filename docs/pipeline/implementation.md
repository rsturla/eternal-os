# Implementation and load tests

Start with one coordinator, PostgreSQL for the queue, an object store for
immutable files and native workers for x86_64 and aarch64. Give Git writes
and release signing separate identities. Pause the repository for installation.

## 1. Find the work

Build a full dependency graph first. Index files, RPM capabilities, image
bases, locks, services and tests. Then add incremental planning. Compare the
old and new graphs so a deleted file or a new provider cannot escape detection.

| Change | Check |
| --- | --- |
| Image lock | Resolve pinned inputs per platform. Test the image and derived images. |
| RPM | Resolve affected requirements, rebuild changed consumers and check ABI, installability and upgrades. |
| Service | Test its image, API and schema against existing clients. |
| Unknown input or policy change | Require review and a full plan. Stop if inputs remain unknown. |

Store shared base digests in named locks. Index references by lock name.
Record the resolved index and platform digests in each snapshot. Hash only
the entries a target consumes. When a pin changes, enumerate its consumers
and publish the impact list for review. Keep that transition together.

Compare incremental results with clean plans on randomized edits. Require
zero missed builds or tests. Parse manifests in a bounded sandbox under
installed policy. A PR cannot change the rules used to approve itself.

## 2. Build once

Deduplicate webhook deliveries and queue work by input digest. Hash the
command, environment, file tree, locked dependencies, platform, builder,
toolchain, policy and trust pool. Mirror external inputs by digest.
Workers lease jobs from PostgreSQL. Reject results from expired attempts.

Run builds in disposable VMs without credentials or network access. A trusted
supervisor hashes outputs and signs the input and output digests. Verify both
before reuse. Keep fork previews in a separate store and rebuild reviewed
fork changes in the controlled pool. Reject forged or conflicting results.

Share one running job per digest within each trust pool. Cache verified
layers near workers and upload missing blobs once per destination. Pin active
builds, accepted snapshots and supported releases. Recheck references before
collecting expired objects. Reserve room for a repair build in both stores.
Pause new bulk work before it can consume that reserve.

## 3. Land one batch at a time

Group related bot edits before opening PRs. A shared pin gets one PR with all required owner reviews. Update one
GitHub check per PR at state changes only. Queue API calls within the observed
installation budget. Back off on throttling and block merges until current
approvals can be verified.

Limit concurrent bulk jobs on each architecture. Reserve slots for people
and urgent fixes, and guarantee bulk work a share. Build large changes in
the background. Once ready, prioritize them by original enqueue time.
Take the oldest ready group, freeze its
PR heads and rebase mechanically onto the current main SHA. Return conflicts
to the author. Replan the combined tree and run the checks from step 1.
Reuse test results only for identical inputs, subjects and test harnesses.
Always check combined installability and cross-target compatibility. If a
rebase needs long builds, return that group to preparation and let other
ready groups proceed. Keep coupled changes together when splitting failures.

An independent verifier checks plan coverage, results and both architectures.
Replicate and pin the snapshot and inputs in two failure domains. Bind the
parent, exact commits, heads, snapshot, policy and expiry to signed evidence
from the verifier and review authority.

Only the Git writer can advance main. Recheck signatures, current owner
approvals, heads and policy. Fast-forward only if the parent still matches.
Otherwise discard the batch decision and replan. Approval withdrawal after
the final read can race the push. Freeze and investigate late withdrawals.

Kill the writer during a push. Before retrying, reconcile Git with the stored
snapshot by tip SHA. Confirm no partial batch, missing snapshot or duplicate
merge. Test a stale approval and two PRs that pass alone but fail together.

## 4. Release independently

Select a landed snapshot. Verify provenance and revocations. Copy OCI images
by digest. Sign RPMs and verify their payloads still match. Test installation
and upgrade from the live release, including any required intermediate steps.

Read back both RPM repositories, image indexes and service versions. Advance
one signed, versioned channel pointer conditionally. Clients pin that version
for the operation. Retain old files until all supported operations finish.
Test an interrupted upload and a stale mirror. Neither may expose a mixed release.

Stop admission before storage reserves run out. For rollback, publish a new
version pointing to verified good content. Provide a forward repair for
already upgraded clients. Revoke compromised keys and quarantine affected
outputs and dependants before resuming.

## 5. Load test

At c8f80384 the repository had 161 package directories. The busiest UTC day
in a sample of 1,000 commits had 234 commits. Use 161,000 RPM targets and
234,000 changes/day as stress inputs. Add 10,000 images and 1,000 services.
Commits are a proxy. Also replay 1,000 times the measured queue arrivals.

**Throughput is changes per batch divided by seconds per batch.** At 2.71
changes/s, a batch of 30 must finish in under 11.1 seconds on average to
keep up. At 12/s it gets 2.5 seconds. Count lock edits and PRs separately.
Grouping helps only if validation time grows more slowly than batch size.

### Launch criteria

Replay a day of traffic with a 15-minute burst at 12 edits/s. During the
run, change one base used by 10,000 dual-platform images. Repeat with cold
caches. Require all five checks before opening the queue.

1. **Merge throughput.** The queue stays bounded at steady load and drains
   the burst within 30 minutes. For unrelated warm changes, p95 time from
   ready to landed stays below two minutes during the rebuild. Record
   preparation time separately so waiting cannot disappear from the report.
2. **Fan-out.** Account for all 20,000 platform results. Inject one ARM
   failure. Neither main nor the channel may accept a partial update.
   Repair it and finish the update under continued traffic. Reuse unchanged
   successful results. Verify one coordinated release.
3. **GitHub.** Compare 10 and 10,000 consumers. Both use one update PR and
   one summary check, with no per-image API calls. Simulate throttling and
   duplicate webhooks. Require recovery without duplicate work or stale merges.
4. **Storage.** Measure unique bytes, transferred bytes and peak occupancy.
   Verify one stored copy per digest per destination. Interrupt publication
   and run garbage collection under pressure. All pinned content must remain
   readable and the repair reserve must remain available.
5. **Planning.** Edit one leaf lock in both fleets. Require the same set of
   visited targets and no full catalog scan. Compare both the leaf and shared
   base plans with clean plans. Require no missed work.

If capacity falls short, tune the limiting resource and repeat. Never skip
a gate. Verify the first snapshot and rehearse recovery before reopening.
These are proposed tests. No throughput result has been measured.
