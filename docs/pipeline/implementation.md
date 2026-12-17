# Implementation plan and acceptance gates

Build these components in order. Each section ends with a test that must pass
before the next component relies on it. Numbers are proposed starting limits.
The [capacity test](#7-qualify-the-system) decides whether they work.

## 1. Define the records and build a replay harness

Use PostgreSQL for coordination, an immutable SHA-256 object store for bytes,
and a registry for OCI distribution. Keep the scheduler stateless. Partition
work by target hash and platform. Keep only sequencing state per branch.
Use versioned canonical JSON, explicit units and domain-separated hashes.

| Record and unique key | Contents |
| --- | --- |
| Event (installation, delivery ID) | Verified webhook body digest, receipt time, processing status |
| Change (repo, PR, head) | Base, owner decisions, bot identity, supersession and enqueue time |
| Candidate (parent, ordered heads, policy, attempt) | Exact rebased commits, tree, graph root, plan digest and state |
| Action (trust domain, digest) | Dependencies, resource class, lease epoch, attempts, signed result and subscribers |
| Snapshot (tip SHA) | Immutable map to graph, inputs, outputs, test evidence and parent snapshot roots |
| Admission (candidate, nonce) | Snapshot digest, reviews, signatures, expiry, epoch and disposition |
| Generation (channel, sequence) | Previous pointer hash, landed tip, signed inventory root and test receipts |

Use a transaction to save each transition and an outbox entry. Consumers deduplicate
by event and expected record version. Model the allowed transitions explicitly.

```text
queued -> planned -> running -> verified -> sealed -> authorized -> landed
any pre-authorization state -> rejected | superseded
landed -> staged -> release-tested -> published
landed -> skipped (record reason and replacement)
```

Keep release state separate from admission. Reconcile missing webhooks from Git
and PR state. Replay duplicate and reordered events, including a force-push
followed by a delayed success. Assert one current head and no stale success.

## 2. Build the reference planner first

Define manifests for RPM recipes, image contexts and service targets. Put a
reviewable lock beside each image, with platform-specific base, package and
source digests. Keep generated RPM buildroot solutions in snapshots. Pin seed
RPMs, compiler, macros, external indexes and bootstrap stages. Import sources
through a separate fetcher with allowed origins, redirect limits and integrity
checks. Mirror the bytes before use. Never resolve a floating tag in a worker.

Parse in disposable sandboxes with byte, CPU, expansion and graph limits.
Reject duplicate keys, escaping paths, malformed locks and executable configuration.
The installed planner accepts typed records only. Require owner triage before
spending a full rebuild on an unknown path.

1. Enumerate the entire tree. Record file ownership, glob membership, build,
   test, runtime, ABI, base-image and service edges per platform. Index
   requirements by capability, including absent and alternative providers.
2. Solve against immutable input catalogs. For cycles, use explicit bootstrap
   stages, then rebuild against final providers. Reject unresolved cycles.
3. Add the incremental path. Diff both old and new indexes, including deletions,
   conflicts, obsoletes and newly matching providers. Re-solve affected queries.
   Propagate changed outputs and interfaces until stable. Fail on oscillation.
4. Have an independent verifier walk the changed paths and reverse indexes
   from the authenticated parent. Require coverage of its conservative set.
   Recompute affected locks and reject missing tasks. Use the full solver
   when locality cannot be proved. Run nightly full comparisons and freeze
   admission on any omitted work.

Differential-test random edits against clean plans, including new providers,
a removed library, changed glob, shared SDK and architecture-only dependency.
Require identical solutions and no missed tests. Rebuild from mirrors with
all upstreams offline.

## 3. Execute and attest actions

Hash the action type, command, declared environment, platform, CPU features,
builder and toolchain digests, policy, trust pool, input file tree including
modes, exact resolved dependency bytes and test harness. Include time, version
and Git metadata when observable. Hide other checkout files and normalize
timestamps. If isolation cannot bound an input, disable reuse and block
promotion until it is pinned. Test keys include the actual subject digests.

Run native x86_64 and aarch64 workers in disposable VMs. No host sockets,
shared writable volumes or ambient tokens. Use separate identities, storage
and networks for preview and controlled builds. Only the supervisor can
register a cache result. It rehashes outputs, checks the inventory and signs
an in-toto statement with the action, materials, pool, builder and subjects.
Recheck provenance, revocation and bytes on read. Quarantine divergent outputs
for one key. Require independent matching rebuilds for trust-root changes.

Lease one execution per key. Attach other candidates as subscribers. Remove
cancelled subscribers and stop work only when none remain. Accept completion
only for the current attempt and epoch. Retry infrastructure faults twice
with jitter. A failed test blocks admission. Preserve logs for diagnosis.

Attempt forged receipts, preview cache writes, expired leases, malicious archives,
hidden network reads and mismatched outputs. Require rejection in every case.

## 4. Schedule and validate batches

Use weighted fair queues per architecture. Start with 40% human, 30% bot,
20% bulk and 10% emergency capacity. Lend idle slots and reclaim on task
boundaries. Age within classes and cap concurrent work per owner. Authenticate
bots by installation and app ID. Coalesce updates before opening PRs, up to
50 related locks per PR or 60 seconds. Never silently replace a human edit.

Sequence up to 32 ready PRs per batch with a two-second fill timer. Bound total
predicted work too. Start with two speculative successors. Allow overlap only
for disjoint read/write sets including resolver queries. Disable speculation
for a class when parent misses or wasted CPU exceed 10% over 15 minutes.
Restore one level per healthy window. After six split attempts, hold the
unresolved group for diagnosis. Allow a five-minute fixed-parent window after
two bulk retries, only once the expensive actions are ready. Emergency fixes
can preempt it. Replan any unfinished work when the window ends.

Run the combined installability solver on both platforms. Check every supported
profile, conflicts, file ownership, version ordering and upgrades from supported
releases. Cache unchanged solver partitions only with a proof of independence.
Run fresh installs, native smoke tests and affected reverse-dependency suites.
Require boot and bootstrap tests for core changes. For services test old and new
clients against both schema versions. For images inspect each manifest, scan
the software inventory and start each platform image by digest.

Inject a passing pair that fails together and an ARM-only failure. Verify that
neither invalid combination lands and an unrelated ready change makes progress.

## 5. Seal and land through separate authorities

Run the sequencer with a standby. Elect via a transactional lease and increasing
epoch. Require the current epoch on state changes, pin operations and writer
requests. Keep speculative objects local until sealing. Verify inherited
subtree receipts and replicate new objects, including source inputs, to both
stores. Pin the complete root in both stores before signing. Use a fresh commit
identity per attempt. Reject any conflicting tip mapping.

Require a human owner review on the exact head under installed ownership rules.
Require two independent owners for changes to policy, builders or the gate.
Verify that replay applies the reviewed patches mechanically. Return conflicts
or changed patches for review. Never run PR hooks. Log each reviewer, head,
base, timestamp and decision. The snapshot verifier and review service each
sign the full admission with separate KMS keys. Record both in an append-only,
externally witnessed log. Expire unused admissions after five minutes.

The only principal with Git write access is a narrow ref-update gateway.
Protect main against all other writes, deletion and force pushes. Test these
rules in a disposable repository before committing to this hosting arrangement.

```text
authorize(admission):
  check witnesses, both signatures, pins, epoch, expiry and active policy
  refresh heads, ownership, reviews, vetoes and required checks
  verify exact commit chain from expected parent to sealed tip
  consume nonce and persist one in-flight intent under branch lock
  push the exact fast-forward with expected old ref
  read Git to resolve outcome, then record landed or invalidate
```

Serialize cancellation and authorization at the gateway. An approval withdrawal
on GitHub after the final read can race the push. Define authorization as the
cutoff, audit later vetoes and immediately freeze for review. If the organization
requires atomic live GitHub review enforcement, require a server-side gate
before launch. A client-side read cannot provide it. The gateway itself remains
a trusted component. Limit its credential lifetime and audit every ref change.

Do not issue a competing intent after a timeout. Fence the previous writer,
drain outstanding requests and reconcile Git before failover. If the result is
uncertain, stay stopped. Tombstone rejected admissions and descendants. Report
the landed range on each PR and close it after confirmation. Only batch tips
are supported snapshots. Intermediate rebased commits are history.

Kill each component before and after every durable write and push. Replay stale
signatures after failover, a policy change and a rebase. Require zero unauthorized
tips, no missing snapshots and recovery within five minutes for a clean failover.

## 6. Publish, retain and repair

Select the latest eligible landed tip at least every ten minutes. Record skipped
tips. Never skip a required schema or upgrade step. Test the actual jump from
the current release. Serialize channel updates independently of Git.

- Verify membership in landed history, admission at land time, current release
  policy, revocations and all subject digests. Use separate HSM release keys.
  Record the unsigned and signed RPM hashes and verify that signing preserved
  headers outside the signature section and payload. Generate final repodata.
  Copy OCI manifests and layers by digest. Attach signatures and provenance.
- Stage under immutable generation paths. Cover SRPMs, both binary repositories,
  OCI indexes, service versions and evidence in one manifest. Exercise clean
  installs and upgrades from staged bytes. Read back from every serving origin.
  Exclude lagging mirrors. Publish TUF metadata with the timestamp last using
  an expected previous version. Pin offline threshold root keys in clients.
- Clients check expiry, version and hashes, persist the highest seen versions
  and pin one manifest. Retry another origin for the same digest. Configure DNF
  with generation URLs and deployments with digests. Mutable tags are aliases
  only. Roll services out gradually and halt on errors. Keep schema changes
  backward compatible through the rollback window.

Reserve space for two full repair builds. Stop speculation at 75% occupancy.
Stop ordinary admissions at 85%, reserve breach or one hour of release lag.
Resume below 70% with reserves restored and lag below 20 minutes. Keep the
current tip, last good tip, active leases, pending releases, supported releases
and at least 30 days of published generations. Support operations up to 24 hours
after retirement. Mark from replicated pins, then recheck after a 48-hour grace
period before deletion. Preserve audit records and forensic holds separately.

Continuously probe fresh installs and service health. Freeze both pointers
within five minutes of a confirmed regression. For compromise, index by signer
and material digest, revoke keys, trace downstream subjects and prioritize
clean recovery of the current channel. Rotate roots with old and new threshold
signatures. Drill key loss, lagging mirrors, interrupted uploads, rollback and
concurrent garbage collection monthly. Require clients to see one intact
generation throughout each drill.

## 7. Qualify the system

At c8f80384 there are 161 package directories. The busiest UTC committer day
in the last 1,000 commits has 234 commits. Reproduce the sample with

```sh
git ls-tree -d c8f80384:packages | wc -l
TZ=UTC git log -1000 --format=%cd --date=format-local:%F c8f80384 | sort | uniq -c | sort -rn | head
```

Use 161,000 package targets, 10,000 images and 1,000 services. Treat 234,000
changes/day (2.71/s) as a stress proxy. Commits do not measure queue arrivals.
Collect real enqueue, preparation, approval, landing and publish timestamps
before the pause. Repeat with 1,000 times the measured arrival trace as well.

Budget each bottleneck separately. For example, at 3 changes/s and 60 uncached
worker-seconds per change across both architectures, 70% utilization needs
258 slots. At 12/s it needs 1,029. Size each pool from measured fan-out and
retry cost. At 100 MB of unique outputs per change, 234,000 changes consume
23.4 TB/day before replication. Measure actual unique bytes and retention cost.

Count incoming edits, PRs and batches separately. For example, with 80% bot
edits grouped 20 per PR, 12 edits/s becomes 2.88 PRs/s. This saves review and
API work. All 12 edits still need impact analysis. Measure the actual grouping
ratio per owner and include a run with no grouping.

At 24 changes per batch and one decision per second, the writer can sustain
24/s. With three batches in flight at 12/s, combined validation must finish
within six seconds on average. If it takes 60 seconds the ceiling is 1.2/s.
Measure this first. At steady
2.71/s the two-second timer may collect only six changes. Record realized
batch sizes and include the timer in end-to-end latency. Precompute expensive action tests, increase safe bot grouping
or extend the batch window within the latency budget. For example, at
12/s and 60 seconds per validation, three concurrent batches need at least
240 edits each. Pack compatible bot edits into larger PRs and validate this
case separately. If human traffic alone exceeds the limit, the design fails
qualification. Never omit a combined gate to hit a latency target.
Budget GitHub calls per installation from observed quotas. Batch reads and
coalesce status writes. If even one PR per change exceeds quota, group bot
changes upstream. Reject that workload claim if grouping is impossible.

Replay 24 hours at steady load plus 15 minutes at 12/s, with 80% lock edits,
15% RPMs and 5% services. Repeat cold, with a shared base refresh, a compiler
rebuild, 10% failures and a registry outage. Report queue age by class,
critical path, cache hits, wasted CPU, storage, API throttling and cost per land.
Require zero safety violations, bounded queues at steady load, burst drain
within 30 minutes, p95 ready-to-land under two minutes for independent warm
edits and p95 release lag under 20 minutes during healthy operation. Report
bulk completion separately and require progress during sustained churn.

During the authorized pause, create and verify the first complete snapshot,
install branch rules and trust roots, and rehearse a repair. Reopen only after
the fault tests and capacity run pass. Keep serving the last good release
during the pause. These targets have not yet been benchmarked.
