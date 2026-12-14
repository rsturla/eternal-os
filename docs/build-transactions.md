# RPM build transactions

## What triggers a rebuild?

**A recipe edit builds that recipe. Its output decides whether anything else
rebuilds.** A recipe produces all its subpackages on every target architecture.
A consumer is a recipe that used one of those RPMs or has a hard runtime
requirement on it. Weak dependencies such as `Recommends` and `Suggests`
alone do not trigger rebuilds.

**Missing history can widen the build.** For the [audited release from #99](#recovering-history-from-the-99-release),
the planner recovers missing provider history from RPM receipts. It rebuilds
recipes that still lack history on any target. This also applies to smoke
tests and mandatory repairs. An empty selection skips recovery.

| What changed? | What builds? |
| --- | --- |
| Edit `packages/foo/package.yaml` or change a patch, test or other file under `packages/foo/` | `foo`. Even a comment, patch rename or executable-bit change counts. |
| Delete `packages/foo/package.yaml` or rename its recipe directory | PR selection stops. Removing a recipe cannot retire its published RPMs. |
| `packages/foo/README.md` or docs outside recipe directories | Nothing. A nested file such as `packages/foo/files/README.md` still counts as a recipe input. |
| Shared profile, repository URL in a profile, `rpmx-defaults.yaml`, build infrastructure or CI parallelism | Nothing automatically. The next builds use the new settings. A URL edited in a recipe follows the recipe rule. |
| `.rpmx-revision` | PRs build `eternal-release` as a smoke test if no recipe was selected. Otherwise the selected recipes exercise the new builder. |
| Compiler, interpreter, generator or compiler-options recipe | Build the changed recipe. A change confined to tool bytes or default flags adds no consumers. |
| Shared library implementation changes or gains an export | No extra builds if existing interfaces and requirements still work. |
| A library loses a symbol without changing its SONAME | Rebuild consumers that use the lost symbol. Include possible users when imports or bindings are ambiguous. |
| SONAME, library target, dependency order or another incompatible ABI detail changes | Rebuild affected users of that library, including runtime users. |
| A recognized header, static library, object file or linker script changes | Rebuild recipes whose recorded inputs included the RPM carrying that file. Installing a sibling RPM alone does not count. |
| Only pkg-config (`.pc`) or CMake configuration files change | Future builds use the new settings. Existing consumers stay in place unless an explicit rule or portable build input requires a rebuild. |
| A binary RPM or capability disappears | Rebuild affected consumers so their requirements resolve again. A missing replacement can block the transaction. |
| A second stream provides the same build requirement | Check the resolver’s choice. Rebuild the recipe on all targets if the selected RPM changes on any target. |
| A recipe names a specific stream, such as `openssl3-devel` | Keep that stream when another provider of `openssl-devel` appears. Other rebuild rules still apply. |
| Only a runtime alternative appears, or a provider adds a capability that no build requests | No extra builds for that change alone. |
| A capability version changes from 1 to 2 | Keep consumers requiring `>= 1`. Rebuild those requiring `= 1` or `< 2`. If RPM cannot establish compatibility, rebuild conservatively. |
| A provider covered by `rebuild-policy.yaml` changes its fingerprint | Rebuild the listed recipes, or all other recipes for `["*"]`. Editing the list alone does not trigger a rebuild. |
| A portable `rpmx(...)` build input changes | Rebuild its consumers even for a tool-only change. |
| A published receipt fails `rebuild-requirements.yaml` | Rebuild the owner of that RPM even if the provider's output bytes stayed identical. |

Apply every matching row. For example, changing `ar` in `binutils` builds
`binutils`. If the same update changes a static library in a development
subpackage, also rebuild recipes that installed that subpackage. If existing
binaries need a mandatory hardening fix, declare the repair explicitly.

### When a build follows a new stream

Suppose a recipe requests `openssl-devel` and its last build used
`openssl3-devel`. After the wave that adds `openssl4-devel`, the planner
runs `rpmx inputs` against the frozen repository. If the resolver selects
`openssl4-devel`, the planner schedules the recipe and records both names
and the architecture in the rebuild reason. If the resolver keeps
`openssl3-devel`, the recipe stays in place.

The planner skips excluded alternatives and payload-only changes. The resolver
applies version constraints and conflicts. If the resolver cannot satisfy the
requirement, the recipe must wait. If no recipe can proceed, planning stops.
Check the resolver diagnostics under `.work/transaction/readiness/`.

A higher version alone does not guarantee a switch. To keep an incompatible application
on OpenSSL 3, request `openssl3-devel` in its build requirements.

The planner checks direct requirements from the recipe, profile, sysroot and
mandatory build tests. It compares the matching Eternal RPM names across the
locked roots. An indirect build dependency or a runtime requirement alone
does not trigger a stream switch. The source worker verifies that its inputs
match the resolver lock for the selected wave.
The usual ABI, incorporated input and repair rules still apply.

### Checkpoints and diagnostics

**A fresh transaction does not imply a full rebuild.** Changes to shared
profiles, defaults, the builder pin, worker inputs or repair rules can make
a saved checkpoint incompatible. CI then plans again from published RPMs.
Explicit resume rejects the incompatible checkpoint.

Use `./scripts/affected.sh --base origin/main` to preview the recipes selected
by the Git diff. With no common ancestor it selects all recipes. To see why
a consumer was selected after a wave, run
`./scripts/eternal-build explain NAME --state .work/transaction/state.json`.

## How a transaction runs

PR CI starts a transaction through `_start-transaction.yml`. The existing
Commits and Lint checks still run. The old parallel package matrix is no longer
part of PR CI.

The transaction publishes an `RPM transaction` commit status. It stays pending
across worker runs and passes only after the dependency closure settles, all
installed tests pass against the final repository, and the tested candidate is
uploaded. The initial CI run starting successfully does not mean the RPM
transaction has passed. Repository protection requires this status and `RPM freshness`, on the PR and again in the merge queue.

Each CI continuation dispatch calls `_build-wave.yml` to execute one wave.
Its dynamic package matrix calls `_build-package.yml`, which creates one SRPM and complete input records
for both architectures. That package then calls `_build-rpm.yml` on native
runners. Packages do not wait for other packages' SRPMs before starting their
binary builds.

The first wave tries every selected recipe against one frozen repository view.
A recipe can start as soon as its inputs resolve on every target architecture,
even if a provider is also being rebuilt. Declare a minimum version when a build
uses a new API. A missing requirement defers that recipe. An infrastructure
failure or a failed build stops the transaction. When a published RPM fails a
provenance requirement, the planner orders providers first even in the initial
wave. Satisfied requirements leave first-wave parallelism intact.
A repair can require a newer provider revision with identical payload bytes.

Readiness checks use up to eight rpmx processes. Set
`ETERNAL_RESOLVE_WORKERS` to an integer from 1 through 8 to limit concurrency.
Each package and architecture has its own evidence directory. Probes have a
20-minute timeout. A missing report, timeout or operational error stops
dispatch, cancels queued work and reports failures from active probes in
package and architecture order.

The coordinator and source worker use the same local repository URL when
they share a cache. Its identity includes the source tree, recipe hashes,
build release, target architectures, baseline metadata and candidate RPM
checksums. This allows rpmx to reuse resolved roots. A different worker
can resolve from a fresh cache. Shared SRPM production in the pinned rpmx
requires automatic resolution. The source worker checks its input records
against readiness evidence before distributing the bundle. Local repository
paths can differ across machines. Locked packages, build and test roles,
recipe identity and payload checksums must match. Binary workers still
verify the embedded build receipt.

### How the planner checks consumers

After each wave, the planner compares each provider with the version each
consumer actually saw. This catches a provider reverting to its published
version after a consumer built against an intermediate version. Later waves
order repairs by build dependencies. Cycles can build together when inputs
resolve. Runtime requirements alone do not impose build order.

Each recipe records provider names (`consumed`) and binary RPM names
(`locked`) from its build, sysroot and test environments per architecture.
A missing binary lock or comparison history widens the check to the whole
provider. An empty lock confirms that the recipe used no RPMs from the frozen
Eternal repository. The lock excludes seed RPMs and other external RPMs.

After checking system libraries, the planner treats paths containing `/include/`
and files ending in `.h`, `.hh`, `.hpp`, `.hxx`, `.a`, `.o`, `.lo`, `.so`,
`.ld` or `.lds` as inputs that can become part of the consumer's output.

For ordinary system libraries (`lib*.so` and `lib*.so.*` directly under
`/lib`, `/lib64`, `/usr/lib` or `/usr/lib64`), the planner compares ELF
headers, ordered dependencies, SONAME, symbol versions, binding, visibility,
types and data sizes. These checks cannot prove C or C++ type compatibility.
For versioned RPM requirements the planner uses the `python3-rpm` bindings.
Missing bindings, incomplete requirements or a release-specific constraint
prevent it from assuming compatibility when a relevant version changes.

Ordinary comparisons ignore documentation, man pages, info pages and licenses.
Explicit policy and portable providers include those files. Receipts, SBOMs
and local release changes on self-provides and exact sibling pins are excluded.

### Dispatch and retries

A continuation dispatch starts the next wave. Each run has its own job time
limits; there is no long-running job waiting for the entire transaction.
The transaction fails if its closure has not settled after 32 waves.

Source acquisition retries network failures up to three times, with 15- and
45-second delays. This wraps rpmx's own fetch attempts and uses its diagnostic
codes. Digest mismatches, recipe errors, and local storage errors stop
immediately. Assembly, compilation, and tests are not retried. The same source
command runs locally and in Actions.

Published RPM and build-state downloads use the same bounded backoff for
connection failures, short responses and temporary HTTP errors. A downloaded
RPM enters the comparison cache only after its full checksum matches. Permanent
HTTP errors, checksum mismatches and local storage errors stop immediately.

Dispatched run names include the originating PR number, which stays in the
GitHub adapter's context.

Static-archive comparisons ignore archive member timestamps and owners. They
retain member names, order, modes, symbol indexes, and object bytes. RPM and
artifact checksums still cover the exact published bytes. This prevents an
archive-index timestamp from causing another rebuild wave.

When no builds remain, the planner seals the final repository. A final dispatch
runs installed tests in batches of four packages on each architecture. It exports one
`release-candidate` artifact after every acceptance job succeeds. This artifact
expires after 14 days. Intermediate artifacts expire after seven days.

## Running the build application

Start with `./scripts/eternal-build --help`. The command loads the Python package
in `scripts/eternal_build`. No daemon or database is required. Keep the whole
transaction directory, including the baseline and readiness records, together
with its corresponding artifact pool.

| Component | Responsibility |
| --- | --- |
| `domain` | Typed requests, transaction records and checkpoint invariants |
| `planner` | Input selection, consumer impact, wave decisions and readiness |
| `evidence` | RPM fingerprints, ELF interfaces and signed release evidence |
| `services` | Transaction lifecycle, package workers, bootstrap and release preparation |
| `adapters` | Files, RPM tools, repository assembly, local execution and GitHub transport |

For a local native build, start from a clean checkout with the pinned rpmx and
the [native test prerequisites](../tests/fixtures/build-waves/README.md).
Use a new working directory for each transaction.

```sh
build=./scripts/eternal-build
base=https://packages.eternal.sturla.tech
work=.work/local
state=$work/transaction/state.json
"$build" init --state "$state" --arch "$(uname -m)" --build-release "$(date -u +%s)" \
  --base-url "$base" --published "$base/rolling" --packages '["eternal-release"]'
"$build" plan --state "$state"
"$build" execute --state "$state" --artifacts "$work/artifacts" --output "$work/candidate"
"$build" verify --candidate "$work/candidate"
```

`init` resolves inputs and records the first decision. `plan` and `explain` only
read saved decisions. `execute` runs workers, advances the transaction, seals
the repository, runs acceptance and exports the candidate. An empty transaction
exits without a candidate. `verify` checks an accepted candidate against the
checkout. Release preparation with `publish` requires both architectures and
writes a local directory. The separate bucket publisher performs the upload.

Checkpoint reads reject duplicate JSON keys, incompatible schemas, inconsistent
wave numbers, incomplete targets and invalid RPM inventories. Workers still
verify the actual RPM checksums and receipts. The coordinator validates each
checkpoint before replacing the file atomically. Use one coordinator per
transaction. Atomic replacement protects readers from partial writes and does
not arbitrate concurrent changes.

Operations emit JSON events alongside human diagnostics on stderr. Filter for
`event` to find starts, completions, failures and wave decisions. Timings use
`duration_ms`. Transaction events carry the source commit and release counter
in `transaction`, plus a separate `wave`. Command results stay on stdout.

### Local checks

From the repository root, run `mypy` with the versions of mypy and types-PyYAML
in `.github/workflows/_lint.yml`, then `python3 -m unittest discover -s tests`.
The default suite includes [offline planner replays](../tests/fixtures/planner/README.md).
Run the [native RPM suite](../tests/fixtures/build-waves/README.md) separately
on each target architecture.

### Execution adapters

The local executor calls worker services in process. Hosted jobs invoke the
same operations through `worker`, `advance`, `seal` and `candidate`. The older
Python command names remain compatibility wrappers. A separate `context.json`
records the source ref, originating workflow run, and each completed wave's run.
The adapter downloads the precise artifact generations the planner selected,
checks archive hashes, and reports the aggregate commit status. It refuses to
continue after the source branch moves. A new PR commit starts a new transaction.

On a PR update, the adapter checks the previous commit's completed CI runs.
It can recover a completed wave from an interrupted run of the same PR when
the wave number, producing run, source and candidate pool agree. Pending
recipes return to readiness checks. A moved published generation prevents
automatic reuse on a PR update. The merge queue can recheck the locks against
the new generation as described below. A new PR can reuse a settled snapshot whose tree exactly matches
its merged main base. The adapter discovers that snapshot through the merged PR. A manual start can select a completed build with `reuse_run`.
The shared `eternal-build resume` operation verifies the old commit/tree,
baseline metadata, binary inventories and checksums. See
[what triggers a rebuild](#what-triggers-a-rebuild) for checkpoint compatibility.
Old candidates remain available as
bootstrap inputs until their replacements build. Original SRPMs, locks, source
records and consumed-provider views remain unchanged for retained builds.

The planner uses transaction schema 2 for build-input fingerprints. Automatic
reuse skips older snapshots. An explicit attempt to reuse an old snapshot fails
before dispatch.

Reused transactions keep their artifact generation numbers. Retrying unfinished
work with unchanged inputs preserves the original 32-wave limit. Every package runs acceptance against the new sealed repository
on the new commit. Earlier acceptance results cannot satisfy that gate. Changes
to rebuild policy or provenance requirements require a fresh start. The local
adapter can use the same reuse operation with local snapshot and artifact paths.

Source workers download one pool containing the latest canonical candidate
RPMs. The coordinator creates that pool after it validates a wave; old
iterations and build evidence do not enter it. Binary workers receive the
original transaction, shared source RPM, complete input records, and
checksum-verified CAS archive. Each record pins the build root, sysroot, and
source-test environments. Its payload inventory includes test-only dependencies. They can rebuild in a fresh cache without contacting repositories or
downloading previous waves. The pinned rpmx executable uses the shared setup
cache on each architecture.

The final acceptance snapshot contains the sealed repository, transaction,
latest source bundles, and binary pool. Each acceptance batch downloads that
snapshot once. Source-artifact listings are shared per producer run when the
coordinator assembles it. These transfers keep API use proportional to jobs
rather than packages multiplied by all preceding candidates.

An external service can replace this transport and dispatch mechanism while
keeping the shared operations, snapshots, and package workers. It does not
need to interpret GitHub job outputs to calculate dependencies.

The dispatcher needs Actions and commit-status write permission. Fork PR tokens
cannot dispatch workers. Fork PRs still run lint, commit and freshness checks.
A maintainer can mirror an explicitly reviewed fork SHA into the main repository:

```console
GITHUB_REPOSITORY=rsturla/eternal-os ./scripts/eternal-build github import-pr \
  --number 123 --sha <reviewed-40-character-head-sha>
```

The command creates a branch without checking out or executing fork code. It
prints the manual CI command, including the original PR number. A moved fork
head requires a new review SHA. Workers receive no signing or repository keys.

The manual run tests the reviewed commit. To merge it through the queue,
open a replacement PR from the imported branch to main. Link the original
fork PR, credit the author and use a [valid PR title](git-workflow.md#pull-request-titles).
Verify that the replacement head still equals the reviewed SHA. Let its own
required checks pass and enqueue the replacement PR. The queue rejects
the original fork ref even if its manual run passed. Close the original PR
after the replacement lands.

The local adapter remains available for builds without GitHub dispatch.

## Publication

`release.yml` promotes the accepted candidate from the merged PR. It does not
call the old parallel build matrix. Rebase merges change commit IDs, so the
adapter looks up the queue run by its `queued-tree-<tree>` artifact and checks
the run's repository, event, workflow and Git tree. The marker only identifies
the queue commit. A successful CI run on that commit must supply the accepted
candidate or the transaction must have reported no RPM changes. For merges
outside the queue the adapter checks the original PR and merged commit.
The shared `eternal-build publish` command verifies the candidate
inventory, RPM checksums, source manifests and final acceptance repository on
every production architecture. It rejects a different tree or rpmx revision.

Release preparation retains unchanged published binary and source RPMs. It
rejects changed baseline packages outside the candidate's replaced source
families. It then signs RPMs without recompilation. The publisher uploads RPMs
before metadata indexes and writes `rolling/build-state.json` last. The build
state records the merged commit, original candidate commit, recipe hashes and
the providers locked for each recipe and architecture. New builds replace those
records and unchanged recipes retain theirs. See the
[first-run exception](#what-triggers-a-rebuild) for older repositories.
An empty selection skips publication.
Only one release can publish at a time. A release stops if main has moved before
publication. Signing and storage credentials exist only in the release job.

For a retry on main, `workflow_dispatch` accepts an optional `candidate_run`.
The same tree, acceptance and baseline checks apply. Missing or expired candidates
fail instead of rebuilding implicitly. A successful transaction with no RPM
changes skips publication. Candidate retention remains 14 days; intermediate
snapshots expire after seven days. These transaction artifacts need no R2 side
repositories or R2 cleanup tasks.

## Recovering history from the #99 release

The release from #99 predates published input locks. A nonempty transaction
checks the published manifest and the inventory for each target against three
SHA-256 digests in `scripts/eternal_build/evidence/recovery.py`. Each inventory binds recipe ownership,
source names, RPM names, versions, checksums and the choice of one small RPM
per recipe. The planner checks the downloaded RPM against its checksum before
it reads the receipt. The receipt identifies historical inputs by source and
binary name. An input can predate the version that shipped in #99. Replacing
any RPM in that published inventory disables recovery for its architecture.

This works for #99 because its archived input locks prove that all inputs came
from Eternal and no separate test roots existed. Receipts alone omit repository
origin and test roots. Other releases use their published history. If history
is missing and recovery cannot establish it, the planner schedules the affected
recipes. A checksum failure or download error stops the transaction.

The planner keeps the original manifest in `published` for checkpoint checks.
It writes recovered locks to `recovered` in the ignored transaction state.
Unchanged recipes also receive package-local hashes in place of the old hashes
that included shared files. A new build replaces its recovered entries.
The next successful release stores the combined history in
`rolling/build-state.json` in the package bucket. No generated locks go into Git.
Recovery repeats until publication. Remove the migration code and pins when
#99 is no longer a supported baseline for new transactions or rollback.

To [repeat the audit](../tests/fixtures/planner/README.md#receipt-recovery),
compare a transaction against the final #99 archive before the archive expires.

## Merge freshness

An unrelated change on main can leave a PR's RPMs valid. The merge queue
checks the exact combined tree before GitHub merges it.

| Change since the PR build | Queue action |
| --- | --- |
| Both branches changed the same recipe, even in different files | Stop and ask the author to rebase. A package's top-level README does not count. |
| Only unrelated documentation changed | Reuse verified RPMs if the transaction still matches. |
| Another package was published | Resolve the original builds again on each architecture. Reuse the set only if the locked inputs still match. |
| An input lock, worker input, recipe plan or requested set changed, or the checkpoint expired | Plan fresh work for this PR and its affected consumers. |
| A candidate checksum or manifest disagrees with its checkpoint | Stop and investigate the inconsistent evidence. |

The queue accepts one open, same-repository PR targeting main. CI fetches
its head and compares the queue tree with Git's merge of that head and the
current base. If a prior package merge has yet to reach rolling, planning waits
up to 15 minutes. If publication is still behind, fix the release and requeue.

A reusable checkpoint must belong to that PR head and contain completed
builds. The planner imports all those builds together or discards them together.
It still checks for new repairs, seals the final repository and runs acceptance
on both architectures before promotion. A PR with no RPM work needs no candidate.

### Enable the queue

Land the workflows on main first. Keep strict branch protection during rollout.
Require `Commits`, `Lint / Lint`, `RPM transaction` and `RPM freshness`.
Configure the main merge queue for rebase, one concurrent build and one PR
per group. Allow enough time for the publication wait and a full transaction.
Verify a queued merge and its release before relaxing the requirement for PR
branches to be up to date. Keep the queue mandatory when relaxing that setting.
Older PR branches may need one rebase to pick up the new workflow.

## OpenSSL bootstrap follow-up

OpenSSL retains its upstream `COMP_*` entry points for consumers built against
Fedora headers. Its zlib, zstd and Brotli compression backends stay disabled.
Removing those entry points with `no-comp` is a separate bootstrap transition.
Build Python and other consumers against Eternal's `no-comp` headers, replace
seed tools that still require the APIs, and accept the complete candidate
repository before publication. Rebuilding against the compatibility headers
continues to permit references to those APIs.

## Tests

`test-build-waves.yml` builds real A → B → C → D fixtures natively on both
architectures. It verifies exact preceding-wave lock checksums, final installed
behavior, unchanged interfaces, a same-wave generator update, deliberate build
and acceptance failures, the wave limit, and a binary rebuild in a fresh cache with no coordinator
repository or candidate directories. See [the fixture instructions](../tests/fixtures/build-waves/README.md).

`test_actions_build.py` checks artifact corruption, archive traversal, wave-to-run
selection, and source-branch movement at the GitHub boundary. Those checks are
separate from the native RPM tests so other adapters can reuse the latter.

## Input availability and new dependency chains

A transaction can introduce a provider and its consumers in the same merge
request. Planned recipe capabilities order follow-up waves. They do not prove
that an RPM is available for a build.

Before dispatch, the planner builds one repository snapshot and runs `rpmx
inputs` for each eligible recipe on every target architecture. This resolves the
same build, sysroot and enabled source-test inputs as source preparation, with
the same profile and repository exclusions. Only recipes that resolve on all
targets enter the wave. Candidates from that wave become available in the next
snapshot.

For example, a new B builds before A when A requires B. Within a dependency
cycle, published RPMs can supply compatible inputs. If a new stream is missing,
its consumers wait while a resolvable cycle member builds first. Existing input
fingerprints still drive further rebuilds after provider interfaces change.

Readiness reports are kept under the transaction's `readiness/` directory.
Unsatisfied dependencies defer a recipe. Network, authentication, invalid recipe
and other resolution failures stop planning. If packages remain but none can
resolve, the planner reports blocked providers and target diagnostics. Supply a
compatible seed or an explicit bootstrap stage to break such a cycle.

### Clean bootstrap entry point

After verifying the local ladder, run `./scripts/eternal-build bootstrap --plan-only`
to resolve the first downstream wave. Omit `--plan-only` to build through the native pass.
This mode uses the same bounded probes and decision partition as a rolling transaction.
It starts from the captured seed and verified ladder outputs, exposes completed outputs
only to subsequent waves, then drops the seed and rebuilds all production recipes.
A stall leaves the missing capabilities and solver diagnostics in `wave.json`.
This local mode has no published baseline, release destination or publication step.

### Signed build evidence

During a signed release the publisher inspects the final RPMs, including unchanged
binaries, and writes one compressed object per architecture under `rolling/evidence/`.
The SHA-256 names cover the compressed bytes. A detached OpenPGP signature in
`build-state.json` covers its canonical JSON with the signature field omitted,
including the object references, recipe hashes and locks. The bucket receives
objects and a content-addressed copy of the signed manifest before the rolling
manifest changes. Preserve those objects for rollback.

Set `ETERNAL_METADATA_KEY` to a trusted public key file to require signed state
and pin its signer. During migration, without that setting the planner accepts
legacy state and obtains the public key for signed state from the configured
HTTPS origin or local mirror. This trusts the origin for key distribution.
The planner verifies signatures, object hashes, architecture and every RPM's
source, name, EVR and checksum against the frozen repository before using the
index. A mismatch stops planning. Legacy generations use conservative decisions.

### Inspect a saved plan

Run `./scripts/eternal-build plan --state .work/transaction/state.json`
to see the dispatch decision and provider views. The `dry-run` alias reads the same
file without running rpmx, touching the repository or writing new state. Replace
`plan` with `explain NAME` for one recipe. Follow a changed provider by passing its
name to `explain`. For a stalled bootstrap, pass the corresponding `wave.json` as
the state. For example, `explain rpm` shows available and missing capabilities,
while `explain dnf5` reports whether it is waiting for `rpm-devel`.

### Final linkage checks

Before signing the manifest, the publisher checks the complete release RPM
inventory, including retained and external packages. It rejects missing dynamic
libraries, versioned imports without matching definitions and unresolved strong
imports in executables, following their transitive dependencies. A plugin may
resolve unversioned references in its host process. The check cannot establish
those bindings or prove that a program's runtime search path finds the intended
library. Installed tests remain necessary.
