# Implementation and load tests

Pause merges during installation. Keep the last public release available.

## Cloudflare services

Deploy four Workers with separate credentials and deployment permissions.
Each Worker owns its [SQLite-backed Durable Objects](https://developers.cloudflare.com/durable-objects/api/sqlite-storage-api/).
Use one local transaction for each decision. Exchange IDs and immutable
evidence references between objects.

1. **Coordinator.** Expose only the signed GitHub webhook. Deduplicate events,
   persist work and report checks. Run reconciliation here. Its bot can
   propose updates but branch rules deny it writes to main. It cannot sign
   admissions or releases.
2. **Validator.** Monitor affected PRs using the dependency index. Invalidate
   evidence when consumed inputs change. Prepare the cumulative snapshot
   and replicate its signed landing record before reporting readiness.
3. **Git writer.** Expose only a private [service binding](https://developers.cloudflare.com/workers/runtime-apis/bindings/service-bindings/)
   to the coordinator. Accept batch proposals and evidence references.
   For landing, load signed evidence by attempt ID and check GitHub
   independently. Never accept a caller-supplied ref or command.
   Only the writer can record a confirmed landing.
4. **Publisher.** Read confirmed landings and verify Git history independently.
   Only the publisher can request release signatures and switch the channel.
   Keep signing keys in the signing service. Run package signing, transfers
   and install tests as separate trusted jobs outside Workers.

### State ownership

Scope every object name to the repository and environment.

| Worker | Object and key | State it owns |
| --- | --- | --- |
| Coordinator | `BuildTransaction` per attempt, with child objects per platform and shard | Expected work, completed results and evidence roots |
| Coordinator | `BuildJob` per trust pool and action digest | Current lease, subscribers and verified result |
| Coordinator | `Reconciler` per update group | Desired version, open PR, deadline and retry time |
| Validator | `Validation` per attempt | Combined checks, snapshot references and staged proof |
| Git writer | `MergeQueue` per branch | Indexed proposals, confirmed tip and one pending push |
| Publisher | `ReleaseChannel` per channel | Selected snapshot, pending publication and confirmed generation |

### Delivery and recovery

[Cloudflare Queues](https://developers.cloudflare.com/queues/reference/delivery-guarantees/)
can deliver a message more than once. Save the state change and outgoing
message together in the sending object. Schedule a wake-up for the earliest
pending retry before returning. Send after commit. Retry unconfirmed
sends with the same ID using a [Durable Object alarm](https://developers.cloudflare.com/durable-objects/api/alarms/).
The receiver records the ID and transition together before acknowledging.
Check the attempt and expected version to reject stale messages. Reload
authoritative state on a version gap. No transaction spans two objects.

Use [scheduled triggers](https://developers.cloudflare.com/workers/configuration/cron-triggers/)
to revisit stalled work from active batch and release manifests. Reconcile
Git and the signed channel pointer before retrying uncertain writes. The
publisher can discover landed snapshots from Git even during a coordinator
outage. Archive completed records in R2 and prune local history only after
the retry window. Keep a version marker to reject old deliveries after
pruning. Never reuse an attempt ID.

Use isolated native runners for x86_64 and aarch64. Keep artifacts in R2
and an independent second store. Limit runners to scoped transfers through
their supervisors. Test each Worker outage separately, replay notifications
and verify that a compromised coordinator cannot authorize a push or publish
an unverified snapshot. If an object is unavailable, pause decisions that need it.
Clients must still be able to fetch the last signed release.

## 1. Find the work

Store immutable graph and index partitions in R2. Pin their root digest
in the snapshot. Build a full dependency graph first. Index files, RPM
capabilities, image bases, locks, services and tests. Then add incremental planning. Compare the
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
Queue consumers request a lease from the matching `BuildJob` before dispatch.
Require the current lease token on completion. Reject expired attempts.

Partition large plans by platform and action hash. Each child compares
signed results with its expected action list and emits one digest of the
complete set. The parent checks all expected shard digests. Send only the
verified batch verdict and evidence root to the validator. Missing results
block completion even if duplicate messages inflate a delivery count.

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

### Background work

Issue one signed change manifest per PR head. Bind it to declared inputs,
outputs, platform and test results. Recheck consumers of changed inputs
using both dependency indexes. When the validator cannot prove independence,
require the full combined checks. No unresolved work enters admission.

In `MergeQueue`, index each proposed attempt by ID,
predecessor, expected parent SHA, ordered PR heads, exact proposed tip,
tree and policy version. Append the oldest ready group to the last proposed
tip, or to main if the queue is empty. Rebase once and preserve those commits
through landing. Return conflicts to the author. This index reserves order.
It contains no platform results or validation slots. If a slow change blocks
the predicted order, remove its suffix and prepare an independent group on
the actual parent. Never skip a required dependency.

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

### Admission deadline

Call the writer only when both replicas are complete and the proposed
parent is the confirmed tip. Start the clock at writer ingress, before the
branch object receives the request. Budget 500 ms at p95 and 1 s at p99
through dispatch of the conditional Git update. The absolute send deadline
is the earlier of two seconds from ingress and evidence expiry. Pass the
same deadline through every read and check it immediately before sending.
Never restart the clock for an internal retry.

On timeout before an intent, discard the unsent suffix and replan with
backoff. A late response must have no side effects. If an intent exists,
resolve it first. Never expire a possibly successful push by timer.

Only the Git writer can advance main. Serialize the final decision for the
first active attempt. Recheck signatures, expiry, current owner approvals,
heads and policy. Fast-forward to the exact tested tip only if the parent
still matches. Confirm Git before retiring the attempt.

If a batch fails, changes or leaves the queue, invalidate its attempt and
all successors in one local `MergeQueue` transaction. Reject late completions by attempt ID.
Cancel unshared jobs and replan the surviving PRs on the last valid tip.
Never publish a speculative snapshot. Bound background concurrency by
available workers and an operator ceiling. Increase it as backlog grows.
Halve the window, down to one, if invalidations waste over 10% of worker
time in 15 minutes. Let existing work drain when reducing the window.

Persist one push intent in `MergeQueue` before sending it. Serialize cancellation
with authorization and resolve uncertain pushes before issuing another.
Approval withdrawal after the final read can race the push. Freeze and
investigate late withdrawals.

Kill the writer during a push. Before retrying, reconcile Git with the stored
snapshot by tip SHA. Confirm no partial batch, missing snapshot or duplicate
merge. Test a stale approval and two PRs that pass alone but fail together.

## 4. Release independently

Record the landed snapshot and expected channel version in `ReleaseChannel`
before publication. Verify provenance and revocations. Copy OCI images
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
per group in its `Reconciler` object. Coalesce newer versions without extending the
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
waiting. Count PRs and platform jobs separately. Estimate concurrent
validations as arrival rate times mean validation duration divided by
mean batch size. At 12 edits/s, 30 edits per batch and a minute of work,
24 concurrent validations just cover arrivals before retries. Replay at
multiple window sizes. Record wasted work and writer occupancy through Git
confirmation. Slow confirmation can still limit throughput.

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
   recovery on the actual Git tip. Verify the admission percentiles above.
   Count timeouts and rejected admissions alongside successful timings.
   Delay a read past two seconds. Require no late write and successful
   revalidation. Delay Git confirmation separately and forbid a second push.
   Report PR preparation, wait for predecessors and time to confirmed landing.
2. **Fan-out.** Verify all 20,000 platform results and any additional
   consumers against the clean plan. Inject one ARM
   failure. Neither main nor the channel may accept a partial update.
   Repair it and finish the update under continued traffic. Reuse unchanged
   successful results. Verify one coordinated release.

   Restart objects between commit and send, and between receipt and
   acknowledgement. Replay duplicate and reordered messages. Require no
   lost jobs, stale lease acceptance, duplicate landings or channel switches.
   Measure peak requests and storage per object against [Cloudflare limits](https://developers.cloudflare.com/durable-objects/platform/limits/).
   Verify that branch queue traffic scales with batches, independent of
   the number of platform jobs.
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

## Implementation decisions after the Durable Objects review

- The writer allocates increasing attempt IDs per branch. A proposal carries
  the expected queue version. The writer checks current heads, branch rules,
  checks and reviews before issuing a push. Periodic resync checks the same
  data even if GitHub webhooks stop. Invalidate on drift.
- Require distinct verifier and reviewer keys on the same evidence. Bind the
  repository, branch, attempt, parent, ordered commits and heads, installed
  policy, snapshot, evidence root and expiry. Recheck policy, revocation and
  deadlines at landing and release. The signing service verifies independently.
- Before sending a push, create an immutable record under the proposed tip in
  both stores. Include the signed evidence and snapshot digest. A record alone
  cannot prove landing. Recover from Git and the record even if all notifications
  are lost. Stop if the last confirmed tip is no longer an ancestor, the branch
  disappears or either copy disagrees. Reconcile uncertain writes before retry.
- Claim work and schedule its retry in one storage transaction. Perform network
  calls outside it. Commit results only for the same claim. Apply delivery IDs
  to private calls too. After bounded retries quarantine failed deliveries and
  alert. Keep the version marker permanently and retain delivery records through
  queue retention plus retry time and clock skew.
- Group subscribers by shard. Request a shared job once per shard. Use random
  leases bound to the worker, with ten-minute expiry and renewal. Verify input
  partitions by digest. Limit a shard to 500 entries. On timeout reject the
  attempt and reschedule its dependants. Keep a failed shared pin out of the ready
  queue while unrelated changes proceed. Require a reviewed repair before the
  coupled set lands. Never silently exclude a broken image.
- Test notification loss, stale heads, branch rewrites, signing outages, missing
  replicas and delayed messages after pruning. Measure queue pressure and
  subscriber counts alongside object traffic. Split dispatch queues by pool
  and platform when measured limits require it.
