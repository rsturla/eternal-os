# Build once and land a tested snapshot

**Proposal for a replacement pipeline.** Pause the repository for installation.
The [implementation plan](implementation.md) gives the build order and acceptance
tests. The [research notes](evidence.md) explain which practices transfer here.

Give one external coordinator responsibility for the merge queue. Let it build
changes as soon as they are ready, combine compatible changes, then advance
`main` once per tested batch. Publish from the stored results. A slow registry
must not force the next developer to wait for a rebuild.

Today the [queue workflow](../../.github/workflows/queue.yml) prepares three
entries at a time. [Merge freshness](../build-transactions.md#merge-freshness)
handles one PR per group and can wait for rolling. It already reuses some RPMs.
The biggest structural change is to give each accepted Git tip its own complete
build snapshot, independent of public release progress.

## How much work must fit?

Start with 161,000 RPM targets and 234,000 daily changes, each 1,000 times
a local sample, plus 10,000 images and 1,000 services. These are test loads.
The [capacity calculation](implementation.md#7-qualify-the-system) shows why
grouping lock updates before opening PRs matters as much as adding workers.

## What must always work

- Every visible main tip has a durable, verified snapshot. It contains a build
  graph, locked inputs, artifacts and test results for both native architectures.
  An operator can check out that tip and fetch its inputs even during a release outage.
- Every advertised release is complete. A client pins one signed generation for
  the whole operation. It can finish against the previous generation after a switch.
- Only reviewed inputs and verified outputs can advance either pointer.
  Missing evidence stops the advance. A timeout never counts as success.

Deploy from signed generations. Only batch tips carry snapshots. Tests
can miss defects and disconnected mirrors can become unavailable. Retain
known good snapshots and exercise recovery.

## One change through the system

1. **Prepare.** A GitHub App records the PR head. A sandbox parses bounded
   declarations. The planner runs installed policy only. It finds affected
   builds and tests in an indexed dependency graph. Workers pull ready tasks from durable queues. GitHub gets one summary
   with the critical path, reasons for rebuilds and links to logs.
2. **Build once.** An isolated builder can produce a promotable result before
   merge. A sandbox has only declared inputs, no credentials or network.
   A separate supervisor records the input and output digests. Preview jobs
   from forks use a separate pool and cache. Repeat those jobs in the controlled
   pool after review. Treat every build script as hostile in both pools.
3. **Combine.** Rebase approved changes onto an exact parent. Prepare at most two
   disjoint successors on predicted parents. Stop on high prediction error.
   Resolve the combined tree again. Reuse individual results only when the full
   action identity and trusted evidence match. Always evaluate the combined gates.
4. **Seal.** Assemble a private snapshot from the parent plus the changes.
   Independently check plan coverage. Mirror all inputs and replicate new bytes
   to two failure domains. Pin the snapshot before issuing a signed
   admission record. Bind the
   parent, proposed commits, final tree, reviewed heads, graph, snapshot,
   policy version and test evidence. Require independent signatures from
   the snapshot verifier and review service. No release key participates in CI.
5. **Land.** A dedicated Git writer verifies admission, current approvals,
   policy and head IDs. It fast-forwards main with an expected old SHA.
   Only this writer may change main. The final approval read is the cutoff.
   Later withdrawals trigger a freeze and review. The ref update selects the already sealed
   snapshot by commit ID. A crash after the update needs no second write for
   readers to find it. Reconcile Git history to recover missed notifications.
6. **Release.** An independent publisher selects a landed generation, verifies
   its evidence again and signs or copies the exact artifacts into immutable
   destinations. Test the final signed representation. Advance one signed
   channel pointer conditionally after read-back. Deployment of services has
   its own canary and rollback. Neither release nor deployment compiles code.

## What changes together?

| Input | Required work |
| --- | --- |
| One image lock | Resolve its platforms, rebuild affected layers, test the image and any derived images. Assemble the index only when all platforms pass. |
| RPM provider change | Resolve affected requirements on both architectures. Rebuild consumers with changed build inputs. Check runtime closure, ABI, upgrades and installed tests. Include dependent images and services. |
| Service change | Test the binary and image, API contracts and compatibility with the previous schema and clients. Require reversible deployment steps. |
| Planner, toolchain or shared policy | Use the installed policy to check the change. Run a full independent plan and the affected integration suite. Activate new authority separately under operator approval. |
| Unclassified input | Require triage before a full build and test. Block if the inputs still cannot be bounded. |

For example, two bots update unrelated image locks while a PR replaces an RPM
that one image installs. Recompute that image's solution. A pinned old RPM may
remain valid if retained and permitted. A changed solution invalidates that
image and its children. The other bot's work survives. A forbidden old lock
needs a reviewed update before the batch can land.

## Keep the queue moving

Group bot updates by owner and shared base. Keep just the latest pending
revision per lock, with a maximum wait before freezing a batch. Never add a
new revision to a frozen batch. Reserve capacity for people, security fixes
and expensive rebuilds on each architecture. Limit speculation by wasted
worker time and storage pressure. Share identical work across candidates.

If a batch fails, split it along dependency boundaries and retest each new
combination. Keep tightly coupled changes together. If both halves pass alone,
report the interaction and validate the second against the first before landing.
Discard all descendant admissions after a parent change. Reuse valid actions.
A long rebuild can prepare off the critical path. Give it a reserved landing
window of up to five minutes if repeated rebases would starve it.

The serial work is one decision per batch. The expensive work scales by
architecture and action. Store the graph and snapshot as immutable shards with
shared unchanged subtrees. A one-lock edit must not scan all images, transfer
a full checkout per worker or rewrite all RPM metadata.

## Failure boundaries

- On coordinator loss, keep serving the last signed release. Resume from the
  durable log, Git and sealed records. Fence stale workers and writers.
- On release failure, keep the previous channel. Continue landing while storage
  and supported upgrade paths remain safe. Stop admission before reserves run out.
- On a bad release, freeze promotion. Issue a higher signed generation pointing
  to verified good content. Ship a forward repair for clients that already upgraded.
- On a broken main tip, quarantine it and freeze ordinary merges and releases. Build a reviewed revert or fix
  from the last good snapshot, validate it against the actual tip and advance
  through the same gate. Never rewrite history or waive checks.
- On suspected compromise, revoke affected identities, quarantine their outputs
  and all dependants, and revalidate from a clean root before resuming.
