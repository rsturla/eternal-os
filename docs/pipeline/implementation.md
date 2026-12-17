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
| Unknown or shared input | Require review and a full plan. Stop if inputs remain unknown. |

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

## 3. Land one batch at a time

Coalesce pending bot edits by lock before opening PRs. Reserve worker capacity
for human changes and urgent fixes. Take the oldest ready group, freeze its
PR heads and rebase mechanically onto the current main SHA. Return conflicts
to the author. Replan the combined tree and run the checks from step 1.
Keep coupled changes together when splitting failed batches.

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

Replay a day of traffic with a 15-minute burst at 12/s. Include a shared
base update, cold caches, a failed architecture and a registry outage.
Measure queue age, GitHub calls, worker time and storage. Target a steady
queue, burst recovery within 30 minutes and p95 under two minutes from
ready to merge for independent warm changes.

If workers saturate, add workers. If combined tests dominate, first increase
batch size. Consider testing a second batch in parallel only if measurements
still show a gap. Never skip a gate. Verify the first snapshot and rehearse
recovery before reopening. These targets are unmeasured.
