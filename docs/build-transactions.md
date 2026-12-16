# Native builds and release recovery

Use one coordinator per transaction. Keep its transaction directory and artifact
pool together. Set `ETERNAL_METADATA_KEY` to a trusted public key file to
require signed state. Otherwise the origin supplies the key for signed state
and legacy unsigned state can be accepted.

## Who runs the next wave?

Manual CI on `build-infrastructure` uses the [staging coordinator](../services/coordinator/README.md).
Python makes all package and dependency decisions. The Worker orders dispatches
and stores run IDs. GitHub hosts the runners and retains the build evidence.

```mermaid
flowchart TD
    P[Python planner on Actions] -->|Transaction checkpoint| A[GitHub artifacts]
    P -->|OIDC token, root run, phase and wave| W[Cloudflare Worker]
    W -->|Check caller and record child run| D[Durable Object per transaction]
    W -->|Dispatch CI with snapshot run, wave and SHA| C[GitHub Actions]
    A -->|Checkpoint and candidate RPMs| C
    C -->|Build results from both architectures| P
    C -->|When the planner selects acceptance| T[Fresh container tests]
    T -->|Reports| A
```

The staging path ends at acceptance. It never signs or publishes packages.

## Local native builds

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

### Checkpoints and diagnostics

**A fresh transaction does not imply a full rebuild.** Changes to shared
profiles, defaults, the builder pin, worker inputs or repair rules can make
a saved checkpoint incompatible. PR builds then plan again from published RPMs.
Selection, publication and CI orchestration edits alone preserve the checkpoint.
The planner still compares the selected recipes and validates the saved evidence.
Explicit resume rejects the incompatible checkpoint.

Before resolving a new wave, the planner removes changed or retried builds
from the candidate repository. It also removes builds that used those RPMs
directly or indirectly on either architecture. Each wave records those inputs
before a later wave can replace a provider. A recipe that needs its own tool
must obtain it from a configured baseline repository or an explicit bootstrap
stage. An earlier revision of that recipe cannot supply the tool.

When rolling advances between PR updates, CI checks a completed build from
the previous head of the same PR against the new baseline. It compares
the selection, recipe plans, policy, RPM evidence and resolved inputs on
both architectures. Each build sees the new baseline and the candidates
available before its wave. A recipe can use its own published RPM, but it
cannot use its own candidate or candidates from the same or a later wave.

A change to a dependency version, release or checksum alone does not require
a new build. CI verifies the old and new RPMs and applies the repair rules
above to the binary that the recipe used. For example, a compatible shared
library update can keep a consumer. A lost symbol that the consumer uses,
an unsatisfied version constraint or a changed static archive requires a
new build. CI also checks Go source files and their package version because
the Go compiler builds the standard library into executables. A change of
provider, a missing RPM or missing lock evidence requires a fresh build.

CI retains the original locks and records the verified interfaces by RPM
checksum for later queue checks. Corrupt RPMs stop the run. Workers still
require exact inputs.
Acceptance still checks the resulting candidate.

Use `./scripts/affected.sh --base origin/main` to preview the recipes selected
by the Git diff. With no common ancestor it selects all recipes. To see why
a consumer was selected after a wave, run
`./scripts/eternal-build explain NAME --state .work/transaction/state.json`.

## Prepared merge groups

GitHub owns merge intent, reviews and the one-PR rebase queue. The controller
has read-only access to pull requests. It cannot remove a PR or add it back.

For package and Markdown changes, check **RPM candidate / #N** before you
enqueue a PR. The status gives the main commit and links to the preparation
run. Wait for a successful result on the current main commit. The status
is informational. It appears after PR CI passes and the controller selects
the PR. Rebase the PR if the status reports a conflict. Infrastructure
changes do not get this status. Only the admission stored in the coordinator
can authorize a package merge.

1. PR CI builds and tests the selected packages. The controller on main
   selects open, same-repository PRs with a successful RPM transaction.
   It skips drafts and prepares up to three candidates concurrently.
   Running preparations for the current head, main and generation keep
   their slots. Superseded runs may finish but cannot authorize a merge.
   The controller fills free slots in GitHub queue order, then considers
   other open PRs newest first. If any queue page fails or takes more
   than ten seconds, it uses newest-first order for the whole pass.
2. Each preparation combines confirmed main with exactly one PR head.
   The controller reads Git objects without executing the proposed tree.
   It dispatches CI on `ci/rebuild/<PR>/<base>/<source>/<head>` only for
   package and Markdown changes. Infrastructure changes use the ordinary
   merge group checks.
3. CI checks the input locks against the confirmed repository. It can reuse
   compatible RPMs from the PR or its previous accepted preparation. It
   rebuilds incompatible inputs and affected consumers in the background.
4. The controller checks lint and the accepted artifacts for both architectures.
   It saves the head, base, combined tree, RPM generation and artifact digests
   before it reports success. An empty transaction needs no RPM artifact.
5. The merge group reads the admission once. It checks the exact tree and
   generation. The final status check verifies the live group and artifacts.
   A missing or stale admission fails immediately. The merge group cannot
   dispatch a build.
6. Release publishes the accepted candidate in order. The controller checks
   the successful main push receipt, queue marker, candidate source, manifest
   and both repository indexes. A documentation or test-only change can
   leave the RPM generation unchanged.

A main update invalidates all earlier admissions, even for unrelated PRs.
The controller prepares each new combined tree independently. This can
repeat acceptance work. If GitHub removes a stale entry, wait for the new
candidate status and enqueue the PR again. A PR withdrawn before the
controller upgrade also needs explicit re-entry.

CI completion, main pushes and scheduled runs trigger reconciliation.
The controller retries a stalled preparation once after an hour if no wave
is active. A manual **Prepare queue** run can retry an exhausted attempt
after the same cooldown. Production does not use the staging backlog.

### Production activation and recovery

1. Keep the merge queue and all four required checks active for main.
   Start activation between merge groups. Leave `INTEGRATION_URL` unset.
2. Dispatch **Build coordinator** on main. The `coordinator-production`
   environment allows only main. Its Cloudflare token has the Individual
   Workers Editor role on `eternal-build-production` only. The Worker
   must already exist. The production Worker has separate storage and only
   accepts updates from the main queue workflow.
3. Verify the published manifest and both indexes against the last release.
   Set the repository variable `INTEGRATION_PIN` to a JSON object with
   `main` (the current main SHA) and `rolling` (the result of
   `integration.published(rolling_url)`). The published commit can precede
   main only if the queue baseline check finds no package build changes.
4. Run **Prepare queue** on main with `bootstrap=true`. Verify that the
   returned commit, tree and published pin match. If main moves, repeat
   the pin and bootstrap steps before activation.
5. Set `INTEGRATION_URL` to
   `https://eternal-build-production.robertsturla.workers.dev/integration`.
   Run **Prepare queue** without bootstrap. Confirm a prepared ref, its CI
   result and the corresponding entry in `state.ready`.

If publication fails, rerun the failed **Release** push run. A manual
dispatch cannot certify a push. To roll back, let any admitted merge
finish publication first. Remove `INTEGRATION_URL` and verify the next
group uses normal planning. Recheck the pin before reactivation.

### Recover an unpublished RHEL seed

Normal seed builds use [the bootstrap process](../bootstrap/README.md).
Use recovery only when **Prepare accepted release without rebuilding**
failed on the current main push, **Publish repository** was skipped and
rerunning the same publisher cannot fix the error.

1. Open a publisher repair PR from a branch in this repository based on
   current main. Keep recipes and profiles unchanged. If UBI has changed,
   repeat the checksum and Red Hat signature checks in the bootstrap
   process and update only the affected seed’s `rhel-inputs.json` pins.
2. In **Actions → CI → Run workflow**, select the repair branch. Leave
   `phase` at `start`, set `recovery_pr` to the PR number and
   `failed_release_run` to the numeric run ID from the failed Release URL.
   Leave the other inputs empty.
3. Wait for the manual CI run and RPM transaction to pass. Use the normal
   merge queue. A new PR head or main commit requires a fresh dispatch.
4. Verify that the main push published the seed for both architectures and
   that **Prepare queue** confirmed the new rolling generation before
   switching to the native recipe.

The dispatch verifies the failed push and compares rolling with the
coordinator. Only newly added packages with reviewed RHEL pins can be
outstanding. CI plans from that published commit. The merge group still
checks the repair against current main and revalidates the PR build.
A 14-day artifact binds the dispatch to the PR, its exact head and the
two base commits. After merge, Release and the coordinator use that record
to verify the queue marker. Only a successful main push can confirm rolling.

## Publishing a generation (private staging)

The [staging workflow](../.github/workflows/publish-staging.yml) runs
independently of merge checks. Pushes that change the publisher rehearse
a release in a disposable R2 prefix. After the queue controller is enabled,
`STAGE_PUBLICATION=true` lets it dispatch the workflow on
`build-infrastructure` following confirmation. A scheduled reconciliation
retries failed runs. The dispatcher remembers the run ID for each target.

The publisher reads the confirmed backlog from the coordinator and checks
the commit, tree, accepted artifact digest and transaction before assembling
a complete repository. It starts from the pinned rolling baseline, then
uses the previous private generation. If the job restarts, the accepted
artifact digest in `confirmed/current.json` identifies the last completed
release. A missing parent stops publication.

1. Check the confirmed commit and tree, the repository indexes and every
   RPM in both binary repositories and SRPMS. This requires a full repository.
2. Hash the manifest of files and the expected parent. Write each file
   under `generations/<hash>/rolling/` only if absent. Read back and verify
   every object before storing `generations/<hash>/manifest.json`.
3. Replace `current.json` only if its ETag still matches the expected parent.
   The first publication requires an absent pointer. Retries keep the original
   parent and recognize an already completed switch.

A reader must resolve `current.json` once per build and use the same
`generations/<hash>/rolling/<arch>/` URL for every DNF request. The rehearsal
interrupts uploads and the switch, then installs both pinned generations
into separate offline roots. Staging keeps full copies of each generation.
It never clears the public release backlog or changes the public repository
URL. The existing release workflow remains responsible for public rolling.

## Merge freshness

An unrelated change on main can leave a PR's RPMs valid. The merge queue
checks the exact combined tree before GitHub merges it. Only PR CI can
compile packages, on a PR branch or an off-queue rebuild ref. Infrastructure
changes use the original merge group checks and require manual recovery.

| Change since the PR build | Queue action |
| --- | --- |
| Both branches changed the same recipe, even in different files | Stop and ask the author to rebase. A package's top-level README does not count. |
| Only unrelated documentation changed | Reuse verified RPMs if the transaction still matches. |
| Another package was published | Resolve the original builds again on each architecture. Reuse builds with matching locks or verified compatible dependency releases. |
| A lock is incompatible, worker inputs or the recipe selection changed, or the checkpoint expired | Run fresh PR CI outside the queue for a confirmed stale entry. |
| A new consumer repair or provider switch needs a build | Remove the confirmed stale entry and rebuild outside the queue. |
| A candidate checksum or manifest disagrees with its checkpoint | Stop and investigate the inconsistent evidence. |

The queue accepts one open, same-repository PR targeting main. CI fetches
its head and compares the queue tree with Git's merge of that head and the
current base. If a prior package merge has yet to reach rolling, planning waits
up to 15 minutes. If publication is still behind, fix the release and requeue.

A reusable checkpoint must belong to that PR head and contain completed
builds. The planner rechecks locks before it reuses binaries.
It still checks for new repairs and seals the final repository. A PR with no
RPM work needs no candidate.

### Selective package acceptance

CI looks for a successful acceptance run on the same PR branch and commit
as the restored checkpoint. Its verified candidate must name that checkpoint.
Local builds opt in with `execute --previous-candidate PATH` after `resume`.
Omit the option or explicitly request a CI checkpoint to force fresh tests.

The planner reads rpmx's installed environment locks for each architecture.
It checks the subject RPMs, recipe, source manifest, execution policy and
checksums of installed inputs, competing providers and packages that
conflict with or obsolete those inputs. Index timestamps and
unrelated packages can change. Missing locks widen the comparison to the
entire RPM inventory. A report that omits a recorded environment lock fails
verification. Missing or expired candidate evidence schedules tests.
A checksum mismatch fails verification.

An edit confined to output tests can use the published packages or the
original candidate's unchanged SRPM and binaries. Build checks remain build
inputs. Each native batch receives metadata and fetches candidate RPMs for
its subjects, tools and dependencies. Rich requirements fall back to all
native candidates. Export checks every source and binary and preserves
the original acceptance run and repository digest on reused records.

Run all installed tests against rolling on a native host with the pinned rpmx.

```sh
./scripts/eternal-build accept-rolling --arch "$(uname -m)" --output .work/rolling-tests
```

**Test published RPMs** runs this check weekly and on demand on both
architectures. Each scheduled or manual job records the current rolling commit
in `generation.json` and rejects a change during the run. These sweeps log
and skip recipes absent from both the published hashes and RPM inventory.
Missing published RPMs still fail. These jobs have read-only access and
never sign or publish. Require a successful full run before the first
production promotion.

PR and merge-group checks require every requested subject from the rolling
generation selected during planning. If rolling changes before or during
testing, CI rejects the result because the new generation can change which
packages need testing. Once publication finishes, rerun the full PR workflow
or re-enqueue the PR if the merge group failed. Retrying only the test job
keeps the stale generation pin.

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
