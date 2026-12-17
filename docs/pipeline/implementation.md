# Implementation and load tests

Pause merges during installation. Keep the last public release available.

## Cloudflare services

Deploy three Workers with separate credentials and deployment permissions.
Use PostgreSQL for durable queue state. Give each Worker a distinct database
role through [Hyperdrive](https://developers.cloudflare.com/hyperdrive/).
Disable query caching for queue state and authorization decisions.

1. **Coordinator.** Expose only the signed GitHub webhook. Deduplicate events,
   persist work and report checks. Run reconciliation here. Its bot can
   propose updates but branch rules deny it writes to main. It cannot sign
   admissions or releases.
2. **Git writer.** Expose only a private [service binding](https://developers.cloudflare.com/workers/runtime-apis/bindings/service-bindings/)
   to the coordinator. Accept an attempt ID, load the signed evidence and
   check GitHub independently. Never accept a caller-supplied ref or command.
   Only the writer can record a confirmed landing.
3. **Publisher.** Read confirmed landings and verify Git history independently.
   Only the publisher can request release signatures and switch the channel.
   Keep signing keys in the signing service. Run package signing, transfers
   and install tests as separate trusted jobs outside Workers.

Record a durable work item before notifying another Worker. Use
[scheduled triggers](https://developers.cloudflare.com/workers/configuration/cron-triggers/)
to recover missed notifications and reconcile Git, pending pushes and release
state. Deduplicate retries by attempt ID or channel and generation. Each
service must resume without waiting for the coordinator to restart.

Use isolated native runners for x86_64 and aarch64. Keep artifacts in R2
and an independent second store. Limit runners to scoped transfers through
their supervisors. Test each Worker outage separately, replay notifications
and verify that a compromised coordinator cannot authorize a push or publish
an unverified snapshot. A shared database outage pauses all state changes.
Clients must still be able to fetch the last signed release.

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

## 3. Validate batches in parallel and land in order

Group related bot edits before opening PRs. A shared pin gets one PR with
all required owner reviews. Update one GitHub check per PR at state changes
only. Queue API calls within the observed installation budget. Back off on throttling and block merges until current
approvals can be verified.

Limit concurrent bulk jobs on each architecture. Reserve slots for people
and urgent fixes, and guarantee bulk work a share. Build large changes in
the background. Once ready, prioritize them by original enqueue time.

Start with two validation slots. In PostgreSQL, record each attempt's ID,
predecessor, expected parent SHA, ordered PR heads, exact proposed tip,
tree and policy version. Append the oldest ready group to the last proposed
tip, or to main if the queue is empty. Rebase once and preserve those commits
through landing. Return conflicts to the author.

Plan and test each cumulative tree independently against its declared inputs.
Start successor work as soon as the commits exist. Share identical jobs and
wait only for required outputs. Give the first batch priority over speculative
work. Never treat an unverified predecessor as a trusted snapshot.
Reuse test results only for identical inputs, subjects and test harnesses.
Always check combined installability and cross-target compatibility. If a
rebase needs long builds, return that group to preparation and let other
ready groups proceed. Keep coupled changes together when splitting failures.

An independent verifier checks plan coverage, results and both architectures.
Replicate and pin the snapshot and inputs in two failure domains. Bind the
parent, exact commits, heads, snapshot, policy and expiry to signed evidence
from the verifier and review authority. Include the attempt ID and reject
evidence for superseded attempts.

Keep scheduling and reconciliation credentials read-only for main. Test
branch rules in a disposable repository. Require the writer to enforce
required reviews and checks on the frozen heads and reject other writers,
deletions and history rewrites. Report the landed commit range on each PR
and close it after confirming the push.

Only the Git writer can advance main. Serialize the final decision for the
first active attempt. Recheck signatures, expiry, current owner approvals,
heads and policy. Fast-forward to the exact tested tip only if the parent
still matches. Confirm Git before retiring the attempt and filling its slot.

If a batch fails, changes or leaves the queue, invalidate its attempt and
all successors in one transaction. Reject late completions by attempt ID.
Cancel unshared jobs and replan the surviving PRs on the last valid tip.
Never publish a speculative snapshot. If repeated invalidations waste more
than 10% of worker time over 15 minutes, temporarily admit only one batch.
Restore parallel validation after a healthy interval.

Persist one push intent per branch before sending it. Serialize cancellation
with authorization and resolve uncertain pushes before issuing another.
Approval withdrawal after the final read can race the push. Freeze and
investigate late withdrawals.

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

### Reconcile from main

Run a reconciliation loop in the coordinator after each landing and on a
timer to recover missed events. Use the latest landed snapshot as the record
of what was built. Keep desired versions in an approved update feed separate
from the exact locks used to build. Default to requiring current inputs.

| Difference | Action |
| --- | --- |
| Newer optional dependency available | Allow the locked build within its policy deadline. Group updates by shared pin or owner. |
| PR changes a lock, source or build input | Require matching results before landing. Never relabel an older artifact. |
| Revocation, mandatory fix, expired grace period or incompatible runtime | Block affected merges and promotions. Prioritize a repair and assess exposed releases immediately. |

Record the selected digest, target digest, reason and deadline. Recheck
policy and compatibility at merge and publication. Keep one pending update
per group in PostgreSQL. Coalesce newer versions without extending the
original deadline. Freeze queued heads. Retry failed updates with backoff
and alert the owner before expiry. A failed refresh cannot replace good
content. Never bypass review or write directly to main from this loop.

Test a v1 image with v2 and v3 arriving during validation. Allow v1 only
while eligible. Replay duplicate events and restart the coordinator. Require
one pending refresh, eventual convergence to v3 and no downgrade from a
stale job. Revoke v1 between merge and release and verify publication stops.

## 5. Load test

At c8f80384 the repository had 161 package directories. The busiest UTC day
in a sample of 1,000 commits had 234 commits. Use 161,000 RPM targets and
234,000 changes/day as stress inputs. Add 10,000 images and 1,000 services.
Commits are a proxy. Also replay 1,000 times the measured queue arrivals.

Measure **landed edits per second** over wall time, including retries and
waiting. Count PRs and platform jobs separately. With two slots, 30 edits per
batch and ten seconds per occupied slot, the ideal ceiling is six edits/s.
A slow writer, shared dependencies or invalidated batches can lower it.
Compare one and two slots on the same trace. Record validation time by batch
size, writer time, preparation latency and discarded worker time.

### Launch criteria

Replay a day of traffic with a 15-minute burst at 12 edits/s total. During
the run, change one base used by 10,000 dual-platform images. Repeat with
cold caches. Require all five checks before opening the queue.

1. **Merge throughput.** During the rebuild, sustain twice the steady arrival
   rate in a separate replay (5.42 edits/s for the sample). In the burst run,
   drain the backlog within 30 minutes while normal traffic continues.
   Keep p95 ready-to-land time below two minutes for unrelated warm edits.

   Prove overlap by delaying A until B passes. B must wait, then land without
   retesting if A lands unchanged. Repeat with A failing, an approval withdrawn
   and a writer crash. Require zero stale landings or publications. Verify
   recovery on the actual Git tip and exercise the one-slot fallback.
2. **Fan-out.** Verify all 20,000 platform results and any additional
   consumers against the clean plan. Inject one ARM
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
