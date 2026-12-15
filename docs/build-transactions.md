# Native builds and release recovery

Use one coordinator per transaction. Keep its transaction directory and artifact
pool together. Set `ETERNAL_METADATA_KEY` to a trusted public key file to
require signed state. Otherwise the origin supplies the key for signed state
and legacy unsigned state can be accepted.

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

Run `"$build" explain NAME --state "$state"` to trace a provider. For a stalled
bootstrap, use the corresponding `wave.json` as the state. Inspect resolver
reports in the transaction's `readiness/` directory.

To verify self-hosting, build all recipes on both architectures, run installed
acceptance against the sealed repository and repeat after promotion with the
new generation. A successful dependency resolution alone cannot establish
that the toolchain rebuilds itself.

## Who decides what runs?

**The Python planner decides what to build and why. The coordinator schedules
that work and tracks the result.** A wave is a set of source packages that
can build against the same frozen repository. Only the planner can add a
consumer to the next wave.

### Current release path

GitHub Actions coordinates each transaction. The hosted runners invoke the
same [planner](../scripts/eternal_build/services/transaction.py) that runs
locally. Arrows show the data each step passes on.

```mermaid
flowchart TD
    PR["GitHub pull request"] -->|"Head, base and changed files"| CI["Actions · start transaction"]
    CI -->|"Selected recipes and prior checkpoint"| P["eternal-build · plan or advance"]
    R["Rolling repository"] -->|"Published state and RPM evidence"| P
    P -->|"Sources, snapshot and locks"| B["Native runners · build with rpmx"]
    B -->|"SRPMs, binaries and receipts"| E["Actions · collect wave results"]
    E -->|"Candidate pool and checkpoint"| P
    P -->|"No more rebuilds"| S["eternal-build · seal repository"]
    S -->|"Pinned repository per architecture"| A["Native runners · install and test"]
    A -->|"Accepted RPMs and test results"| C["Actions · pack release candidate"]
    C -->|"Candidate and checkpoint"| Q["GitHub merge queue · verify combined tree"]
    Q -->|"Confirmed main tree and matching candidate"| U["Release job · verify, sign and publish"]
    U -->|"Signed packages and indexes"| R
```

For example, a new SONAME in library A can put B in the next wave. If B
then changes its own interface, the planner adds its consumer to a later
wave. The coordinator never needs a list of consumers. Use
`./scripts/eternal-build explain NAME --state PATH` to inspect the reasons.
A PR with no RPM work can finish without a candidate. A failed build or
acceptance check stops the release path.

### Cloudflare handoff

Solid arrows show the **live staging observer**. Dashed arrows show the
**planned scheduling loop**. The Worker records observations and publishes a
[neutral check](../services/coordinator/README.md#staging-shadow-check).
A `replan` report identifies a changed base. It does not start a build.
The [full R2 replay](#shadow-a-candidate-in-private-storage) runs separately on a
trusted machine. An optional [hosted smoke test](../services/coordinator/README.md#one-time-hosted-read)
reads one manifest through the Worker. The separate
[hosted acceptance test](../services/coordinator/README.md#hosted-native-acceptance)
uses three isolated jobs to compare a restored ABI batch with the original
receipt. These tests cannot approve a merge or publish a release.

```mermaid
flowchart TD
    G["GitHub App"] -->|"Signed PR event and delivery ID"| W["TypeScript Worker · authenticate and filter"]
    W -->|"PR number, head, event base and body hash"| D["Durable Object · deduplicate and record"]
    H["GitHub API"] -->|"Current PR head and live main tip"| D
    D -->|"Pending report and current delivery ID"| A["Storage alarm · recheck head and main"]
    A -->|"Observed head and base comparison"| N["GitHub · neutral staging check"]
    D -.->|"Revision and checkpoint reference"| P["Python planner · select the next wave"]
    P -.->|"wave/v1 decision and snapshot digest"| C["Coordinator · schedule the wave"]
    C -.->|"Assignment, attempt and expiry"| J["GitHub Actions · native runners"]
    J -.->|"Output bytes and receipts"| R["Private R2 staging"]
    R -.->|"Staged objects"| V["Independent verifier"]
    C -.->|"Expected assignment and inputs"| V
    V -.->|"Verified result references"| P
```

| Owner | What it decides | What it hands on |
| --- | --- | --- |
| [Worker](../services/coordinator/src/github/webhook.ts) | Is the delivery authentic and eligible? | A validated PR observation. Forks and drafts cannot start work. |
| [Durable Object](../services/coordinator/src/deliveries.ts) | Is this a duplicate, a stale head or a changed base? | A recorded observation or a request to replan. The base in the event can lag behind main. |
| [Planner](../scripts/eternal_build/planner/handoff.py) | Which sources are ready against this snapshot? | A frozen decision bound to a transaction revision, checkpoint digest and wave number. |
| [Coordinator fixture](../services/coordinator/src/transactions/journal.ts) | Which attempts may run, retry or expire? | A bounded assignment for work the planner selected. A retry gets a new attempt. |
| [Native verifier](../scripts/eternal_build/services/native_verify.py) | Do the RPMs match the assigned source, architecture, output list and locks? | A receipt digest for the journal. Hosted run authentication remains separate. |
| Publisher | Does the accepted candidate match the integrated tree? | A signed generation for fresh container builds. Signing keys stay with the release job. |

### Inspect the next handoff

Run this command with a saved checkpoint and the digest of its
[transaction revision](#coordinator-identity-format-staging).

```sh
./scripts/eternal-build handoff --state "$state" --revision "$revision" > wave.json
```

The [Python exporter](../scripts/eternal_build/planner/handoff.py) emits a
`wave/v1` record. The [TypeScript reader](../services/coordinator/src/wave.ts) checks the
revision, checkpoint digest and wave number against the expected transaction.
The revision comes from the caller. A record alone cannot authorize dispatch.
The [shared fixture](../tests/fixtures/wave.json) exercises this contract offline.

| Decision | Next operation |
| --- | --- |
| `build` | Prepare the named sources against the snapshot and build each target. Return the verified outputs to `advance`. |
| `seal` | Freeze the final candidate repositories before acceptance. |
| `accept` | Test against the exact repository digest for each architecture. |
| `empty` | Finish without publishing a candidate. |

A blocked consumer stays in the planner checkpoint. If no source can run
and blockers remain, the exporter fails instead of reporting an empty wave.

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
| `.rpmx-revision` | PRs build the recipe named in `.rpmx-canary` (currently `eternal-release`) as a smoke test if no recipe was selected. Otherwise the selected recipes exercise the new builder. |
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

### Runtime cycles and repair waves

Build requirements order the work within a frozen repository. Runtime
requirements can appear after compilation. The planner compares each
consumer with the providers in its own build view on each architecture.
Even a capability that appeared and disappeared between two waves can
invalidate a consumer. It cannot satisfy a new build. A break on either
architecture schedules the source again on both.

For example, if A drops a versioned symbol used by B, the next wave
rebuilds B. If B then changes a library used by A, the planner revisits A.
The cycle ends when all consumers are compatible. If two libraries offer
the same SONAME, each must supply the required versioned symbols.
For runtime plugins loaded by name without a declared dependency, add
the hard requirement to the recipe or declare the provider and consumers
in `rebuild-policy.yaml`. ELF imports alone cannot reveal that relationship.

### Checkpoints and diagnostics

**A fresh transaction does not imply a full rebuild.** Changes to shared
profiles, defaults, the builder pin, worker inputs or repair rules can make
a saved checkpoint incompatible. PR builds then plan again from published RPMs.
Selection, publication and CI orchestration edits alone preserve the checkpoint.
The planner still compares the selected recipes and validates the saved evidence.
Explicit resume rejects the incompatible checkpoint.

Use `./scripts/affected.sh --base origin/main` to preview the recipes selected
by the Git diff. With no common ancestor it selects all recipes. To see why
a consumer was selected after a wave, run
`./scripts/eternal-build explain NAME --state .work/transaction/state.json`.

The `history` field records follow-on decisions, including the wave,
reasons, provider fingerprints and binary locks for each architecture.
The planner stops before saving a repeated decision with the same inputs
and interfaces. Changing the build release or retrying a pending wave
preserves the history and the 32-wave limit. A changed recipe starts a
new comparison window. The last saved checkpoint remains available for
inspection and resume. Only a settled transaction can proceed to sealing.

### Preview a package retirement

Run `./scripts/eternal-build retirement-plan --state "$state"` on a settled
checkpoint to see which binaries disappear when a rebuilt source replaces its
published family. Replacement covers both architectures even when a stream
stops producing an output on only one of them.

To preview removing a whole family, pass `--intent proposal.json`. List the
exact published binary names in sorted order for each target. Use an empty
list where the source had no binaries. Use `null` for an unused leaf without
a successor.

```json
{
  "schema": "retirements/v1",
  "families": {
    "libexample-1": {
      "binaries": {
        "aarch64": ["libexample", "libexample-devel"],
        "x86_64": ["libexample", "libexample-devel"]
      },
      "successor": "libexample-2"
    }
  }
}
```

The default image root is [eternal-base](../packages/eternal-base/package.yaml).
Repeat `--root NAME` to inspect another set of package names. The report
traces potential runtime users through cycles, shows recorded build locks
and identifies capabilities with no remaining provider. An affected root
can still work if a compatible successor supplies its dependencies. Missing
locks can hide build users. This report checks names only. RPM version
resolution, ELF verification and a fresh install still have to pass.

The report cannot modify a checkpoint, authorize withdrawal or update rolling
metadata. Recipe deletion remains blocked.

### Native batch replay

The staging worker accepts a subset of a frozen build wave. Pass the exact
`assignment/v1` bytes and checkpoint along with a `native-batch/v1` file
from the [coordinator](../services/coordinator/src/transactions/batches.ts).
The trusted dispatcher must supply the expected digest separately. Computing
it from an untrusted download would let the worker substitute other inputs.

```sh
./scripts/eternal-build worker native-batch --state state.json \
  --assignment assignment.json --batch batch.json --expected "$BATCH_SHA256" \
  --inputs staged --cache .work/batch-cas --output .work/results
```

Each item names a source and the SHA-256 of its verified
`staged/NAME/bundle/manifest.json`. Supply its pinned architecture archive
in `staged/NAME/inputs/` or pass `--payload-store DIRECTORY` with a
[staged object directory](../scripts/eternal_build/services/native_inputs.py).
In this mode the worker reads the pinned rpmx input records, restores
only the requested payloads and verifies both the storage digest and the
original lock digest. A second recipe rechecks cached bytes before use.
The worker checks the planner decision, architecture,
recipe, release and source view. Separate build roots share one job-local
cache. A successful build atomically adds `NAME/ARCH/` to the output with a
`target.json` reference to its binary manifest. Collect complete directories
even if a later build fails. Run the verifier in a trusted checkout with
the original assignment, checkpoint and source inputs.

```sh
./scripts/eternal-build worker verify-native --state state.json \
  --assignment assignment.json --batch batch.json --expected "$BATCH_SHA256" \
  --inputs staged --output .work/results --package "$NAME"
```

The verifier checks each RPM header, the complete planned output list and
the embedded build and sysroot inputs. It returns the source and result
digests for one native target. The coordinator still needs to authenticate
the GitHub run and confirm its lease before recording this receipt. The
fixture exercises this interface with a synthetic assignment. Production
workflows still use individual jobs.

## Merge freshness

An unrelated change on main can leave a PR's RPMs valid. The merge queue
checks the exact combined tree before GitHub merges it. **Package builds
run on the PR branch only.** If the group needs a build, CI fails the required
`RPM transaction` status and GitHub removes the PR from the queue. Rebase
onto main, let PR CI finish and enqueue again. If only the artifacts expired,
rerun PR CI for the current head. There is no automatic re-entry.

| Change since the PR build | Queue action |
| --- | --- |
| Both branches changed the same recipe, even in different files | Stop and ask the author to rebase. A package's top-level README does not count. |
| Only unrelated documentation changed | Reuse verified RPMs if the transaction still matches. |
| Another package was published | Resolve the original builds again on each architecture. Reuse the set only if the locked inputs still match. |
| An input lock, worker input, recipe plan or requested set changed, or the checkpoint expired | Reject the group. Refresh the build on the PR branch. |
| A new consumer repair or provider switch needs a build | Reject the group and rebuild on the PR branch. |
| A candidate checksum or manifest disagrees with its checkpoint | Stop and investigate the inconsistent evidence. |

The queue accepts one open, same-repository PR targeting main. CI fetches
its head and compares the queue tree with Git's merge of that head and the
current base. If a prior package merge has yet to reach rolling, planning waits
up to 15 minutes. If publication is still behind, fix the release and requeue.

A reusable checkpoint must belong to that PR head and contain completed
builds. The planner imports all those builds together or discards them together.
It still checks for new repairs, seals the final repository and runs acceptance
on both architectures before promotion. A PR with no RPM work needs no candidate.

The main queue uses rebase, one concurrent build and one PR per group.
Keep `Commits`, `Lint / Lint`, `RPM transaction` and `RPM freshness` required.
The release workflow uses the queue tree to locate the accepted candidate
after GitHub changes commit IDs during rebase. A queue marker identifies
the run. Publication still requires a matching tree and verified artifacts.

## Hosted builds

Fork tokens cannot dispatch workers. A maintainer who has reviewed the exact
fork commit can import it with the following command.

```console
GITHUB_REPOSITORY=rsturla/eternal-os ./scripts/eternal-build github import-pr \
  --number 123 --sha "${REVIEWED_SHA:?Set the reviewed 40-character fork commit}"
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

For a release retry on main, supply the
accepted CI run as `candidate_run` in the Release workflow. Coordinate manual
publication with CI so only one writer updates the bucket. Preserve signed
manifests and their referenced evidence objects for rollback.

## Incremental publication

The Release workflow runs `scripts/eternal-build publish --incremental` for
an existing rolling repository. It checks the accepted candidate and fetches
the three rolling indexes and their checksummed metadata. It compares retained
binary packages with the accepted baseline. Existing RPM identities in a retry
still require a download to compare immutable headers and preserve original
signatures.

The release directory contains the candidate RPMs and a `.rolling` directory
of previous metadata. Keep them together. Only use this directory with
`scripts/publish-bucket.sh` against the original bucket. It is incomplete as
a standalone mirror.

The publisher adds the candidate to the archive. It removes all replaced
source families from the previous rolling metadata and merges the candidate.
It checks that every resulting package has the expected checksum and rolling
location, and that the archive contains the same bytes. Before uploading,
it checks the rolling and archive indexes against the bucket and lists
both channels to confirm that every retained RPM exists. A mismatch stops
publication. Keep a single writer per bucket. The rolling build manifest is
uploaded last.

When signing is enabled the publisher verifies the previous indexes and
manifest with the release key, checks the signed evidence against the full
binary inventory, inspects the new RPMs and rechecks ELF linkage across the
combined inventory. The first signed generation uses full staging. Unsigned
releases use the existing queue acceptance checks and publish no signed
evidence.

Select `full_publication` on a manual Release run to regenerate metadata
from readable rolling indexes and retained RPMs. There is no archive fallback.
Only signed releases generate evidence. Signing preserves immutable retained
RPMs, including previously unsigned ones. This option does not rotate keys.
The equivalent local command omits `--incremental`. If a prior
publication stopped partway through an index update, inspect the bucket and
the release logs before retrying. A change to an unrelated package requires
a fresh accepted candidate.

## Recovering history from the #99 release

The [independent audit](../tests/fixtures/planner/README.md#receipt-recovery)
established that this release had no separate test roots or external inputs.
Schema 1 receipts alone cannot establish either fact. Retire the recovery pins
when #99 is no longer supported for new transactions or rollback.

## Coordinator identity format (staging)

Python and Cloudflare Worker tests share `tests/fixtures/identity.json`.
Run `python3 -m unittest discover -s tests -p test_identity.py` at the repository
root. Then run `npm ci && npm test` in [services/coordinator](../services/coordinator/README.md) with Node 24.
The current Actions coordinator still uses the existing checkpoints.

Each record is one ASCII JSON object with keys in ascending byte order, no
whitespace, no escapes and no trailing newline. Its ID is the lowercase SHA-256
hex digest of those bytes. All values are strings. Positive decimal IDs have no
leading zeroes. Preserve the original digits when reading GitHub IDs, including
ones that exceed the JavaScript safe integer range. Reject extra fields,
duplicate keys and unknown schemas. Use `identity.canonical(record)` to
serialize a Python revision or assignment. It returns bytes. The Cloudflare
Worker reads and writes the same ASCII data as a string.

- `revision/v1` binds the GitHub repository ID and PR number, the PR head and
  proposed Git tree (40 lowercase hex digits each), and SHA-256 references to
  the verified baseline generation and policy. A new head changes the revision
  even when a build can reuse identical inputs. The freshness check must
  still verify that the proposed tree matches the current base before merge.
- `assignment/v1` binds a revision ID, the digest of the exact work request,
  a random 128-bit attempt ID and an exclusive expiry in Unix seconds.
  Persist the assignment digest before dispatch. Redelivery uses the same
  assignment. A retry replaces it with a new attempt. Compare results against
  the active digest from trusted state and the coordinator clock. Consume the
  assignment once in the same transaction that accepts the result.

Neither ID proves that the caller is authorized or that the output is reusable.
Schema 1 RPM receipts identify the source RPM, output, architecture, build and
sysroot providers, checksums and capability coverage. They omit test roots and
repository origins. The historical recovery path in `evidence/recovery.py`
checks one audited generation. Keep that exception narrow. A new build needs
independent verified locks and output digests, and test reuse needs separate
evidence of the test environment.

### Local release reservations

Use one SQLite ledger per repository for local coordinator tests. The ledger
in `adapters/reservations.py` is separate from the live Actions allocator.
Do not copy it to runners or create one ledger per job.

1. Initialize the ledger once with the highest verified historical build
   release. Pass the latest verified floor to each reservation. Only a
   trusted caller can supply the floor.
2. Reserve a release with a stable source build request digest and an input
   digest that covers all targets. Exclude the dispatch attempt from the
   request. Save the returned release before starting source preparation.
   A retry after a crash gets the same number. A new build needs a new
   request, even if the source name is unchanged.
3. Verify the SRPM and all target outputs before recording their aggregate
   digest. Exclude attempt details from this digest. A conflicting digest
   quarantines the entire reservation. Retain both results for diagnosis.

The local ledger serializes writers and refuses to open missing databases.
Never reset it after a failure. The production coordinator must enforce
the same transitions in durable storage before it replaces the current
wave-based allocator.

### Hosted acceptance inputs

The [seal step](../.github/actions/upload-acceptance/action.yml) uploads a
repository, binary receipts, transaction state and run references for each
architecture. An acceptance job downloads its own architecture and fetches
the selected source bundles from their recorded build runs. The download
step checks the artifact digests, sealed index, source manifests and binary
checksums. It reconstructs the test directories from the sealed RPMs before
running the package tests without a GitHub token in the environment.

Export still needs all accepted subjects and source bundles. Queue recovery
can also restore a completed binary pool. Neither operation requires a second
download of both repository trees.

### Verify native test coverage

Source preparation records the required tests for each architecture in
`acceptance_plans`. Each entry lists the matrix cell, output and test name
and hashes the complete selected definitions. A recipe-wide test covers
all outputs. Optional tests run only when explicitly selected locally.

The native worker and candidate exporter both check the rpmx plan and raw
report. Each required case must pass exactly once on its target architecture.
A package with no required tests records `not-required` and has no report.
The portable candidate retains the report digest and case results beside
the binary checksums, source manifest digest and sealed repository checksum.
For every rpmx environment, export reads the local copy of the root lock
and checks its architecture and root digest against the report. Each root
must contain a candidate RPM matching the subject bytes. The receipt keeps
the resolver and installer digests and all installed package checksums.
The audit compares these inputs independently of runner paths and timings.

Release checks the case results and installed subjects again. Older bundles without a plan need a
fresh run. These receipts alone do not authorize reuse across generations.

### Compare full acceptance runs in staging

Run the audit against two accepted candidates and their expected Git trees.

```sh
scripts/eternal-build candidate compare-tests \
  --before "$previous" --before-tree "$previous_tree" \
  --after "$current" --after-tree "$current_tree"
```

The planner compares native results per package and architecture. It reports
changes to binaries, sources, test definitions, profiles, execution policy
and the actual installed providers. A changed repository timestamp alone
does not change the comparison. Both inputs must pass candidate verification.
This audit runs **after** full acceptance and cannot skip a release test.

To try an installed-test edit, start with the candidate's checkout and
change only a recipe's top-level tests or an output's tests. Keep the sealed
repository from that run, including the directory for the native architecture.

```sh
scripts/eternal-build candidate retest --candidate "$previous" \
  --tree "$previous_tree" --package "$package" \
  --repository "$sealed" --output "$fresh_directory"
```

The command runs the edited tests against the original binaries and records
`retest.json` separately. It leaves the candidate and source RPM intact.
Source tests, build steps, shared YAML aliases, changed context files and
execution policy changes require the normal pipeline. A failed retest
leaves diagnostics without a successful receipt.

### Rehearse a private generation switch

The [staging channel](../scripts/eternal_build/services/staging_channel.py)
uses verified candidate mirrors in the private bucket. Each storage test
uses a unique pointer under `shadow/v1/fixtures/`. A reader resolves the
pointer once and keeps the candidate digest for all subsequent reads.

Before switching, the writer restores the complete candidate and checks
its source, tree and evidence. It replaces the pointer only if the previous
ETag still matches. A retry after a lost response recognizes the committed
target. A rollback verifies the previous candidate and advances the version
again. The new pointer blocks further promotions. A delayed writer holding
the original ETag cannot overwrite the rollback.

This exercise uses synthetic candidates. It has no production signing
credentials or public bucket access. It does not change DNF client URLs.

### Check a signed base image

Run the check on each native architecture with the directory containing
the signed RPMs and `repodata/`. Take the index digest from the trusted
candidate and supply an independently pinned public key. Keep the private
key outside the job. Choose a new output directory for each attempt.

```sh
scripts/eternal-build candidate check-base --repository "$repository" \
  --index-sha256 "$expected_index" --public-key "$public_key" --output "$output"
```

The check verifies the index signature and metadata checksums. It uses
the builder pinned in `profiles/eternal.profile.yaml` with networking off.
DNF5 solves only `eternal-base` and its required dependencies, checks RPM
signatures and replays the transaction in an empty root. The check compares
the installed RPMs with the transaction, checks dependency closure and
runs the [eternal-base startup test](../packages/eternal-base/package.yaml)
inside the installed root. The recipe owns the command. The runner uses
the argument list from `rpmx plan` without adding test tools. The container
is discarded on every exit. Keep `install.log` for diagnostics and require
`base.json` for successful evidence.

[Staging](../.github/workflows/base-image.yml) downloads the current base
closure, substitutes the rebuilt shadow-utils RPM and signs the local copy
with a disposable key on each runner. Each runner compares the rolling
manifest and both repository indexes before and after downloading.
The final job requires matching baseline digests, commit and workflow
run, then records both index and receipt digests in `matrix.json`.
These checks detect drift in staging. They do not authenticate the
unsigned upstream snapshot. This exercises the ownership of
`/usr/bin/nologin` alongside util-linux. It has no release credentials.
Production promotion still needs a trusted signing key and a single
authenticated manifest pinning both architecture indexes.

### Restore a sealed acceptance batch

Run this comparison on a trusted copy of the sealed transaction. Stage once
per architecture. Keep the returned index digest and size with the trusted
checkpoint. Restore only the source packages in a planned acceptance batch.

```bash
index=$(./scripts/shadow-acceptance.py --local "$store" --arch "$arch" stage \
  --state "$state" --artifacts "$pool" --repository "$repository")
./scripts/shadow-acceptance.py --local "$store" --arch "$arch" restore \
  --sha256 "$(jq -r .sha256 <<<"$index")" --size "$(jq -r .size <<<"$index")" \
  --output "$batch" abi-app
./scripts/eternal-build worker accept-batch --state "$batch/transaction/state.json" \
  --artifacts "$batch/pool" --repository "$batch/repository" --packages '["abi-app"]' \
  --arch "$arch" --output "$results"
```

Use a new output directory with an existing parent. The acceptance command
also needs the matching checkout, rpmx and the test profile's tool repositories.
The restore fetches the full sealed native repository so the solver sees all
providers. It fetches only the selected SRPMs, profiles and receipts. The
worker gets independent copies of shared content. The reported byte count
includes the index and counts each downloaded object once.

The native ABI suite repeats the cascade's installed test for `abi-app`
from a local object store on both architectures. It compares the complete
receipt against the original run and records `restored_bytes` separately
from the cascade timing. The package jobs need no storage credentials.

For a private replay, replace `--local "$store"` with
`--r2 "$account_id" "$staging_bucket"` on the stage and restore commands.
The [storage check](../.github/workflows/acceptance-storage.yml) uses synthetic
inputs in the branch-restricted `acceptance-staging` environment. Only its
test step receives the bucket-scoped credentials. It compares the local
and remote index digests and checks the exact object set and byte count.

The trusted test uses the sealed index and assigned package list to issue
[15-minute GET URLs](https://developers.cloudflare.com/r2/api/s3/presigned-urls/)
for the batch. The child process starts with an empty environment. It reads
a JSON map of object keys to URLs on standard input with
`--signed-reads "$account_id" "$staging_bucket"`. It verifies each object
against the separately supplied index. Never log, cache or upload the map.
The links work until expiry, including after the process exits. This tests
the download protocol within one trusted job. It does not isolate untrusted
code running on the same host.

PR workers still use the existing Actions archive. Never pass these storage
credentials to package recipes or an acceptance command.

### Shadow a candidate in private storage

Use `scripts/shadow-candidate.py` on a trusted machine with an isolated copy
of an accepted candidate. Supply the expected tree and commit from the
trusted run. Never use a PR job with storage credentials.

```sh
./scripts/shadow-candidate.py "$candidate" --tree "$tree" --commit "$commit" \
  --local "$store"
```

For staging, install `boto3` (tested with 1.44.4). Use a private R2 bucket
such as `eternal-build-staging`. Set `R2_STAGING_ACCESS_KEY_ID` and
`R2_STAGING_SECRET_ACCESS_KEY` from a [bucket-scoped R2 token](https://developers.cloudflare.com/r2/api/tokens/)
with Object Read & Write. For [temporary credentials](https://developers.cloudflare.com/r2/api/s3/temporary-credentials/),
also set `R2_STAGING_SESSION_TOKEN`. The replay needs only GetObject and
PutObject under `shadow/v1/`. Keep release credentials separate.

```sh
./scripts/shadow-candidate.py "$candidate" --tree "$tree" --commit "$commit" \
  --r2 "$account_id" "$staging_bucket"
```

The command verifies the candidate, stores each file by SHA-256 under
`shadow/v1/`, then writes the manifest last. It repeats the writes to test
conflict handling, downloads into an empty directory and runs the existing
candidate verifier again. Compare the returned manifest digest and size
with the local run. Keep this reference outside the bucket. The count and
byte totals describe candidate files, excluding the shadow manifest and
duplicate transfers. Staging retains objects for recovery tests.

This comparison uses one conditional PUT per file. It does not support
multipart uploads or cleanup. It does not grant permission to publish, replace
GitHub artifacts or establish the identity of an untrusted producer.

The native ABI suite mirrors the export-only candidate into a local store.
It then commits a documentation change, resumes the sealed transaction and
requires an empty build queue with identical build records. It re-runs
acceptance and export under the new tree. For each candidate the test moves
the original directory aside, restores from the store, verifies every file
and compares the candidate manifest with its original bytes.

#### First private R2 replay

On 2026-12-15 two concurrent writers mirrored each x86_64 ABI fixture.
Each writer obtained the same manifest as the local store. Each full restore
passed candidate verification and reproduced the original inventory byte for
byte. A separate read fetched only the manifest and the abi-a target RPMs.
The session permitted GetObject and PutObject for 15 minutes under
`shadow/v1/`. No signing or publication step ran.

| Fixture | Candidate files | Manifest SHA-256 |
| --- | ---: | --- |
| Baseline | 24 | `d28ef3d3d5ade4185868839241f774450087932c0590047073fe9ca49002392d` |
| SONAME cascade | 19 | `d5e521b7bf76eff65a29df560b881dbec0abf81d45d5d36209980b2e56d17d42` |
| Export only | 9 | `3d3eb63b5ee9d2d7f112188410b53153e1e7f851b14995bd294815fa376bf067` |
| Stable ABI | 14 | `059a5674ad4ca7697d1a2b233d7893d31b6b43b24b5e385f1802b25a1b384494` |

These digests identify this run. New builds can produce different RPM bytes.
This exercise does not establish multi-architecture readiness.

### Compare build records

Add `--artifacts "$artifacts"` to the shadow command to verify the original
source bundles and read the embedded receipts with the pinned rpmx. The
audit checks each target lock against the source manifest. It compares the
root role, architecture, name, EVR, source RPM and checksum of each provider
with the receipt. It also checks the build release on source and binary RPMs.
A missing original lock stops this audit.

The report separates normalized build inputs from the exact release and
output record. Test roots and the test profile have their own digest. The
whole recipe and accepted repository remain conservative inputs. These
comparison digests do not authorize skipping builds or tests. The current
candidate archive lacks full input locks, so keep the source bundles through
migration. The four x86_64 replays above matched their local audit digests
using a read-only R2 session and the original source locks.

### Audit private staging storage

Run a read-only audit on a local store. Supply a trusted snapshot outside
the store. Include every active upload as an `object` until a verified
manifest covers it. Use `acceptance/v1` for a sealed acceptance index and
`shadow/v1` for a candidate index. Each entry has `kind`, `sha256` and
`size`. Increment the revision on every root change, including a rollback.

For example, use the local acceptance index from the restore example.

```bash
jq -n --argjson index "$index" '{
  schema: "retention/v1", revision: 1, running: [],
  checkpoints: [$index + {kind: "acceptance/v1"}],
  generations: [], archive: [], rollback: []
}' > roots.json
./scripts/shadow-retention.py --local "$store" --snapshot roots.json --grace-seconds 86400
```

The audit verifies reachable bytes, counts shared content once and protects
all subjects of an acceptance index. It reports recent unreferenced objects
separately using local modification times. A changed snapshot, missing live
object or corrupt retained file stops the audit. The example grace period
is one day. Choose it to cover in-flight writes and recovery.

The report cannot authorize removal. It relies on the caller to supply a
complete snapshot. A future collector must recheck reachability under the
same lock as publication and reservation before deleting anything. There
is no remote sweep or deletion command.
