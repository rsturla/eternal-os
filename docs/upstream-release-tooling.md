# Upstream release tooling design

Status: proposed. Reviewed against Eternal `86969a5` on 2026-12-14.
The examples describe proposed interfaces unless marked as existing.

## Recommendation

Prefer a verified upstream Git release tag. Build from the full commit
that the tag identifies. Keep the commit and deterministic archive digest
explicit. Document new archive exceptions. Existing archives may remain pending
migration.

First add source templates and explicit commit updates to rpmx. Introduce
templates without changing source bytes. Review Git migrations separately.
Enable automatic PRs only after these steps.

Use rpmx for recipe updates and source preparation. Keep Eternal's package
selection, stream policy, bootstrap coupling and pull requests in this repository.
Reuse upstream-monitor for release discovery, subject to the provider work below.
All three must run locally. A hosted catalog, message broker and GitHub Actions
must be optional.

Start with a local `scripts/upstream` command that requires one package per run.
It consumes release observations and creates a deterministic update plan.
It validates the changed recipe and publishes a pull request. A separate `scripts/upstream-all` meta-script enumerates packages.
Poll each unique project feed once per cycle and share the observation
with all eligible workers every two minutes. The worker never scans other packages.
Do not put GitHub credentials, polling or Eternal policy into rpmx.

Keep package-specific update configuration beside the build definition in
`package.yaml`, under `metadata.eternal.update`. Use the opaque `metadata` map in the
rpmx recipe schema. Eternal validates and interprets its namespace.

The target is a reviewable PR within 15 minutes of an upstream release. Full
builds can continue after publication. After source authentication, a PR
with failed or incomplete preparation
must remain a draft and state the failure. Count these separately from successful
updates; an empty notification PR does not meet the target.

## What exists today

At `86969a5`, the checkout contains 119 production recipes and three bootstrap recipes.

| Recipe shape | Count | Consequence |
| --- | ---: | --- |
| Archive sources | 111 | Resolve the official artifact, evaluate its locators and recompute its digest |
| Pinned git sources | 2 | Both glibc streams need deterministic git archive digests |
| No downloaded source | 6 | Explicitly opt out of upstream tracking |
| Recipes with patches | 14 | Check patches against the new source |
| Recipes with multiple sources | 1 | pip has four independently versioned inputs |

These rows overlap. The six recipes without downloads are `basesystem`,
`eternal-base`, `eternal-baselayout`, `eternal-release`, `filesystem` and
`openssf-compiler-options`. The vendored files in `openssf-compiler-options`
need a separate update policy. The bootstrap variants are `make`, `coreutils` and
`golang-1.26`. The ladder also uses production recipes directly.

There is no existing release watcher in Eternal's workflows. PR CI already
checks commit conventions, lints recipes and builds affected packages. Reuse it.
Package locks are currently gitignored because bootstrap roots float. Update PRs
must not start committing locks or change `.rpmx-revision` incidentally.

The pinned rpmx revision is `dcd7cb77e6071dae7736ff5bf29e2eabf59192c7`.
Its existing `bump` command changes the version, resets the release to `1`,
rewrites literal versions in source locators, fetches the rewritten sources and
refreshes their digests before replacing each file. It does not update source
names, resolve transformed tags, handle PyPI content paths or update version
assertions. See the pinned
[implementation](https://github.com/rsturla/rpmx/blob/dcd7cb77e6071dae7736ff5bf29e2eabf59192c7/crates/rpmx-cli/src/commands/bump.rs).

A successful lint check alone does not prove source expansion. In a
local experiment with a templated copy of the OpenSSL recipe, an offline
fetch with an empty cache reported the literal source name
`openssl-${package.version}.tar.gz`. Keep literal locators until a separate
rpmx pin update delivers the feature.

[rpmx PR #80](https://github.com/rsturla/rpmx/pull/80) proposes the first
step. It expands `${package.version}` in source names and locator URLs.
When the Git source is the recipe's sole source, use
`rpmx bump VERSION FILE --git-commit COMMIT`.
For multiple sources, repeat `--git-commit NAME=COMMIT` with each current
resolved name and verified pin. All Git mirrors of one source must agree
on the previous commit. A same-version refresh increments the numeric
release once. Unselected sources must retain their names, URLs and pins.
A literal archive URL containing `extra-1.0.tar.gz` stays fixed even when
the package moves to 1.1. Require the resolver to identify which inputs
follow the package version. If a Git update also needs a new archive,
block automatic publication and review both changes together.

The proposed rpmx code stages split updates under a directory lock and
syncs an undo journal before the first replacement. If interrupted, rpmx
blocks reads of all root recipes in that directory. Run
`rpmx bump --recover FILE` with the original root recipe to restore the bundle.
Recovery restores the original files even if both replacements completed.
If recovery detects later edits, back up the directory and journal outside
the checkout. Undo only those later edits, retry recovery, verify the files
and reapply the saved edits. Never commit `.rpmx-bump.pending` or
`.rpmx-bump-*.tmp` files.

Recover only a transaction the worker started. Discard an untrusted work
directory and replay the plan from a clean checkout. External Git commands
do not share the lock. Verify the complete tree before publication.

Tag discovery and signer verification remain Eternal's responsibility.
Keep unattended publication disabled for each source family until its
resolver, preparation and recovery fixtures pass against the adopted pin.

`rpmx fetch`, `rpmx source`, `rpmx lint`, `rpmx plan` and `rpmx build` already
exist. Source assembly materializes sources, copies context, applies patches,
then runs `source-assembly` steps. The current Eternal recipes have no explicit
`source-assembly:` section. Some preparation happens inside `build.pipeline`,
including pip's vendor replacements. Tracking must cover both forms.

## Ownership and alternatives

| Module | Owns | Excludes |
| --- | --- | --- |
| Release discovery | Provider queries, normalized versions, publication evidence, stream classification, conditional requests | RPM recipes and PRs |
| rpmx recipe update | Schema-aware edits, opaque metadata preservation, source acquisition and digests, release policy mechanics, source preparation, machine-readable results | Interpretation of Eternal metadata, stream choices and GitHub state |
| Eternal update coordinator | Recipe-local update configuration, related bootstrap recipes, retries, branches, PRs and latency records | Duplicate implementations of rpmx fetching or assembly |

The seams are a release observation and a recipe update plan. Local files and a
remote catalog are adapters at the discovery seam. A CLI caller needs no knowledge
of polling storage, provider caches or GitHub event delivery.

A local checkout of `rsturla/upstream-monitor`, inspected at
`5055bdd27c21682cd890fa08585b979032f316e9`, already provides local validation,
network dry-runs, file-backed polling, stream filtering and optional durable events.
Its documented providers include Git tags, GitHub Releases, GitLab releases and
GitLab tags. Do not assume it covers PyPI, GNU directory listings, numbered Bash
patches or Mozilla Mercurial tags. These need providers or verified equivalent
release feeds. Its default timeouts and scheduler settings also need adjustment
and measurement for this target. No changes to that checkout are part of this
design.

Reuse that project through a versioned executable and JSON contract, not a
cross-repository import of its Go `internal` packages. Add a one-shot, persisted
check interface there if needed. Its existing `dry-run --project` discovers
without persistence and is useful for local inspection. The coordinator derives
monitor project definitions from recipe metadata for the requested package.
These definitions are generated inputs, not a second hand-maintained package
catalog. Production must reconcile
catalog state as well as consume events: the first monitor poll establishes a
baseline and does not emit the existing release history.

Renovate is a credible alternative for discovery and GitHub PR management.
Its [custom managers](https://docs.renovatebot.com/modules/manager/regex/) can
extract versions, and a self-hosted installation can run approved update commands.
Eternal would still need rpmx update logic for digests, patch sets and assembly.
Prefer the existing monitor plus a small coordinator here. Reconsider Renovate
if the maintenance cost of PR lifecycle handling becomes larger than expected.
Anitya can supply additional release evidence, but its public detection latency
must not be assumed to meet Eternal's target.

## Local interface

The proposed command runs from any checkout with an explicit repository path.
It uses the same implementation interactively, from a timer and from CI:

```sh
./scripts/upstream-all audit
./scripts/upstream check --package zstd --output /tmp/releases.json
./scripts/upstream plan --observations /tmp/releases.json --output /tmp/update.json
./scripts/upstream apply --plan /tmp/update.json --work-dir /tmp/eternal-update
./scripts/upstream verify --work-dir /tmp/eternal-update
./scripts/upstream publish --work-dir /tmp/eternal-update
./scripts/upstream run --package zstd
./scripts/upstream-all run --jobs 1
./scripts/upstream-all run --jobs 8
```

The meta-script's `audit` validates that every production recipe has enabled
update metadata or an explicit opt-out reason. It also reports unsupported
resolvers and stale checks.
`check` is read-only with respect to Git. It needs network access, but no GitHub
write token. `plan` can replay recorded observations offline. `apply` writes into
a separate checkout and never changes the caller's working files. `verify` uses
rpmx and the repository scripts. `publish` is the only phase that needs repository
write credentials. `run --package NAME` composes these commands for exactly one
package and exits. Later phases recover the package identity from the plan and
reject mismatches. A paired bootstrap recipe remains part of that one package.

Only `upstream-all` discovers package names, excludes explicit opt-outs, controls
worker concurrency and aggregates results. It invokes the worker executable once
per package, with separate output and work directories. It must not duplicate
resolver, comparison, retry or publication logic. A timer invokes the meta-script;
a distributed queue can later invoke the same workers directly.

Each worker emits one versioned JSON result with package, outcome, phase,
retryability, timestamps, plan path and optional PR URL. Outcomes distinguish
`unchanged`, `updated`, `blocked`, `unsupported` and `failed`. Use exit code 0 for
completed checks, including unchanged results, 1 for failed checks and 2 for
invalid invocation. Detailed outcomes live in JSON. The meta-script waits for all
workers, preserves every result and exits nonzero if any required check fails.
Use per-package leases and atomic state writes. Share only a coordinated provider
cache or immutable content-addressed artifacts; never share mutable work files.
Host-wide quotas must still apply when workers run concurrently. A per-package
invocation can query a shared upstream project's feed, but selects and modifies
only the requested package.

Use the repository's pinned rpmx binary. Document host dependencies through the
existing setup scripts and `rpmx doctor`. Source preparation needs a usable build
root and runner, just as a normal local build does. Allow an explicit state/cache
directory under XDG defaults. File-backed state needs no database or broker.
Offline replay requires cached source bytes and prepared roots as well as JSON.

The plan records a schema version, base Git SHA, effective update configuration
hash, recipe hashes,
upstream project/stream, raw tag, normalized version, timestamps, artifact URLs,
immutable commit IDs, expected checksums, intended field edits and check results.
Reject changed inputs before apply or publish. Do not evaluate release text as
shell code. Pass command arguments as arrays.

## Configuration

Store each package's upstream identity, version constraints, artifact selection
and preparation rules in its recipe under `metadata.eternal.update`. Keep these
rules beside the sources and build steps they describe. There is no separate
hand-maintained `upstream/packages/` or `upstream/projects/` configuration tree.
Do not use `package.upstream` as a download endpoint.

The recipe schema includes an optional `metadata` map. rpmx accepts
and preserves this map without interpreting downstream namespaces or expanding
their template strings. Normal recipe validation remains strict outside it.
Eternal's tooling validates `metadata.eternal.update`, including its schema
version, required fields, unknown fields and provider-specific settings. Other
tools can use their own namespaces without changes to rpmx.

The pinned rpmx [metadata tests](https://github.com/rsturla/rpmx/blob/dcd7cb77e6071dae7736ff5bf29e2eabf59192c7/crates/rpmx-language/tests/metadata.rs)
check serialization and verify that metadata leaves the build plan unchanged.
Metadata must survive bump operations, locks and SRPM round-trips. It must not
introduce build steps or recipe variables. A typed rpmx `update:` section can be
considered later if multiple downstream tools agree on shared semantics.

### Define the version once

[Wolfi's GMP recipe](https://github.com/wolfi-dev/os/blob/4cd2fabd75693050e235d8f9466d55893158a5e4/gmp.yaml)
derives the archive URL from the version and pins the checksum separately.
[Wolfi's OpenSSL recipe](https://github.com/wolfi-dev/os/blob/4cd2fabd75693050e235d8f9466d55893158a5e4/openssl.yaml)
derives a Git tag and pins the commit.
[Melange bump](https://github.com/chainguard-dev/melange/blob/8e3ae80e4291c5d34f910e2cadf329ae412aa98b/pkg/renovate/bump/bump.go)
recomputes transforms before it evaluates URLs and refreshes checksums.
Adopt this order with rpmx syntax and RPM release rules.

This proposed OpenSSL migration uses the existing rpmx Git locator.
The placeholders stand for literal pins. The tag pattern below belongs to
discovery. The build needs only the pinned source.

```yaml
package:
  name: openssl3
  version: "3.5.9"
  release: 3

sources:
  - name: openssl-${package.version}
    kind: git
    digest: "sha512:<deterministic archive digest>"
    locators:
      - kind: git
        url: https://github.com/openssl/openssl.git
        commit: "<full verified commit>"
    extract:
      format: tar.gz
      strip-components: 1

metadata:
  eternal:
    update:
      schema: 1
      enabled: true
      upstream:
        provider: git-tags
        trust: openssl-release
        tag: openssl-${package.version}
        repository: openssl/openssl
      version:
        strip-prefix: openssl-
        stream: "3.5"
        prereleases: false
```

For a hypothetical 3.5.10 release, Eternal evaluates the tag pattern with
the candidate version. It verifies `openssl-3.5.10` and passes the full
commit to rpmx. The diff changes version, release, commit and digest.
The source name template and repository URL stay intact.

For the existing archive, use `openssl-${package.version}.tar.gz` as the
name and substitute `${package.version}` in both URL paths. This separate
template change preserves the archive bytes and digest.

Use the same variable in tests that check the exact package version.
Keep compatibility thresholds and independent dependency versions explicit.

### Source expansion in rpmx

1. Load the candidate version and derive any named variables. Allow only
   deterministic, declared transforms, such as replacing dots with underscores
   for a curl tag. Reject unknown names, cycles and failed matches.
2. Expand source names and locator URLs once
   before acquisition. Validate the resulting filenames and locators.
   Exclude shell commands, environment values and matrix variables from this
   shared source context. Keep digests and full commit IDs literal.
3. Use one resolver for bump, fetch, plan, source, lock, build and SRPM
   creation. Record concrete identities in locks and preserve the template
   text in the recipe bundle. An SRPM rebuild must resolve the same inputs.
4. Recompute only the affected pins. Preserve unrelated sources, comments
   and templates. Give the updater both the concrete source changes and
   the minimal recipe diff. Never search arbitrary strings for old versions.

Use a checked source selector for each independent input. Keep a reviewed
resolver for opaque PyPI paths, SQLite release years and Bash patch chains.
A transform can encode a SQLite version but cannot infer its publication year.

### Update policy

Versioned packages also declare a stream constraint, such as `stream: "16"`
for `gcc-16`. A local package instead declares `schema: 1`, `enabled: false`
and a nonempty `reason` in the same namespace. Missing metadata is an audit
failure, not an implicit opt-out.

Keep repository-wide package metadata in `rpmx-defaults.yaml`. Use a
separate, versioned `upstream.yaml` at the repository root for coordinator
settings and trust policy. This file contains no package catalog. rpmx
includes the defaults file in recipe bundles. An edit there can change
bundle digests without selecting any RPMs for a rebuild. Poll intervals
and key rotation must stay outside these build inputs.

Put shared version preferences under `defaults` in `upstream.yaml`.
Merge mappings recursively and replace lists. Recipe values take precedence
only for these preferences. Require an explicit enabled status and identity
or opt-out in every production recipe. Keep polling, concurrency, PR settings,
bootstrap pairing and trust outside the overridable defaults. Use local
credential references or environment variables for secrets.

Hash the reviewed coordinator file and referenced keys in each update plan.
Run the configuration audit on policy changes. Invalidate stale plans and
recheck open PRs before publication. On revocation, also identify affected
published builds and flag them for review. Use explicit repair rules if
maintainers require a rebuild. Test that a key rotation invalidates old
verification evidence without changing any recipe bundle digest.

Update metadata identifies sources by existing names or checked selectors.
Do not assume the first source is the only one. Add stable source identifiers to
rpmx only through an intentional schema change if mutable names become a problem.
Resolvers produce exact field edits. Prefer upstream release metadata over
guessing transformed URLs. Let rpmx derive routine tag spelling.

Every stream has an explicit range. GCC 13 through 16 and Python 3.11 through
3.15 remain separate. The glibc, Perl, Lua and OpenSSL recipes also need their
own stream rules. A new stream produces an actionable discovery record; it does
not rename packages, add selectors or rewrite dependencies automatically.
Reject prereleases unless a recipe explicitly opts in.

Derive participation from [the ladder](../bootstrap/bootstrap.yaml).
Set `bootstrap.<package>.mode` in `upstream.yaml`
to `coupled` or `pinned` for each variant. Require a reason for each pin.
Compare the variant before and after the edit. Reject changes to roots,
epochs or stage policy. Record stage, architecture, recipe hash and result
for each required check. Block merge until all required results pass.
Check production `patch` and both Go streams even when no paired variant changes.
Both production Go streams use the 1.26 seed output. Require evidence from
the affected ladder stages on both architectures before merge. The current
[rebootstrap workflow](../.github/workflows/rebootstrap.yml) requires manual dispatch.
Its job runs only on main and has no PR trigger. Keep these updates under
manual review until local checks or a trusted pre-merge job supply this evidence.

## Source trust

Select the canonical repository independently of release announcements. Separate
source migrations from byte-identical template changes.

1. **Release tags by default.** Resolve the exact tag in the allowed stream.
   [Verify the annotated tag](https://git-scm.com/docs/git-verify-tag)
   against an approved signer and check its embedded name. Record the tag
   object ID, signer and peeled commit. Require a reviewed exception with
   alternative evidence for lightweight or unsigned tags.
2. **Pin the build input.** Pass the full commit explicitly to rpmx.
   Compute SHA-512 over its deterministic archive. Never resolve the tag
   during a build. Reject stale commits on version changes. Keep independent
   sources pinned. Recheck tag identity before publication.
3. **Stable branches.** For glibc, pin the reviewed commit and require forward
   ancestry for routine refreshes. Send history changes for review.
4. **Archive exceptions.** Record why a Git build is impractical. Verify the
   artifact signature or a signed checksum manifest against an approved
   signer when available. A tag signature cannot authenticate archive bytes.
   Require a reviewed exception when authenticated artifacts are unavailable.

With the current rpmx pin, set the source and locator kinds to `git`.
Record the tag in a recipe comment and edit the locator commit manually.
Use `rpmx fetch` to verify the archive digest. Check required submodules
separately because the Git locator does not populate them. When changing
sources at the same version, increment the release and test both architectures.

### Bind release evidence to the recipe

Treat monitor observations as untrusted hints. Before bump, the coordinator
must fetch the tag independently from the configured repository. Match the
verified commit to the proposed locator. Repeat the check against the final
diff in the trusted publisher. Manual updates require equivalent evidence.

Define named trust policies under `trust` in `upstream.yaml`. Each recipe
selects one by ID. Bind each policy to the canonical repository URL,
tag pattern, signature format, approved full
signer fingerprints and paths to reviewed public keys. Use an isolated
keyring. Never import keys from the release feed. Reject an unknown policy
or a repository mismatch. Recipe overrides cannot extend signer lists.
Record the verification tool version, policy hash and signature result.
Retain the first verified tag object and commit per repository and tag
across restarts. Compare them on later observations, even for closed PRs.
Record the reason, scope, reviewer and expiry for each exception. Treat
revocation or expiry as a block until a maintainer reviews the policy.

Load trust policy from the reviewed base. Record verification evidence in
the plan. Block publication, including drafts, for moved tags, changed
immutable bytes, missing required signatures or unapproved signers.
Require separate review for key rotation. Never fall back silently to a
different source type.

### Check what upstream added to the release

A valid signature establishes which key signed the bytes. The signer or
release system can still add code outside the reviewed Git tree. In the
[xz incident](https://www.openwall.com/lists/oss-security/2024/03/29/4),
the release tarballs contained an extra build step. The repository also
contained part of the attack. Either source can carry malicious code.

Compare archive exceptions with Git when a matching commit exists.
Identify the release commit independently of the archive. Verify the tag
and record the full commit as evidence. Compare the unpacked archive with
that tree before applying Eternal patches or executing upstream code.

1. Compare file contents, executable bits and symlink targets. Report
   additions, deletions and changes. Ignore only documented layout differences
   such as the top-level directory name. Record allowed path mappings
   in trusted policy and version the comparison tools with their digests.
2. For generated files, reproduce them in isolation with pinned tools where
   feasible. Compare the results. Never exempt all generated scripts from review.
3. Attach the comparison and tool versions to the plan. Block unattended
   publication for unexplained differences or missing required evidence.
   If upstream supplies no matching commit, require a reviewed exception.
4. Test a correctly signed archive with an extra build step. It must fail
   the comparison even when its digest and signature pass.

Before migration, enumerate Git links from the pinned tree, including
nested dependencies. Record which paths the build requires. Never follow
unreviewed submodule URLs. Verify each required source separately and
block automation if the build needs more sources than the updater supports.

Pilot the OpenSSL migration at the same version. Generate required files
locally with declared tools. Compare patches, license files, timestamps,
outputs, ABI and tests on both architectures. Check the SRPM rebuild and
reverse dependencies. Retain the archive with a recorded reason if the
Git build cannot pass. Never switch source types during an automatic bump.

## Update semantics and source preparation

For a higher upstream version, set `package.version` and reset the recipe's
`package.release` to `1`. Preserve the epoch. Keep generated matrix release
suffixes and release-run `+build<timestamp>` handling under their current owners.
For a new source commit or a vendored dependency at the same package version,
increment the packaging release. Do not reset it or invent a patch version.
Reject an unrecognized release format rather than guessing its next value.

| Family or example | Discovery and update behavior |
| --- | --- |
| GNU archives, GCC and binutils | Use release listings for discovery and map to verified tags when available |
| GitHub projects | Confirm release status with Releases when authoritative. Pin the verified tag commit |
| Python modules | Query PyPI, select a non-yanked sdist, use its exact content URL, check published hashes and record upload time |
| CPython, Perl, Lua, OpenSSL | Bind each stream to its official release feed and artifact layout |
| SQLite | Resolve the release year and upstream numeric archive encoding; neither follows literal version replacement |
| tzdata | Compare year/letter versions; select a coherent archive layout; a GitHub tree and IANA data tarball are not automatically byte-identical mirrors |
| ca-certificates | Track NSS release tags and resolve the matching certdata file through Mercurial metadata |
| Bash | Discover numbered upstream patches, retain the base tarball, vendor the complete contiguous patch chain and update patch-level assertions |
| Readline | Decide explicitly whether numbered patches define packaged patch versions; never assume a new tarball exists |
| glibc-2.43 and glibc-2.44 | Track their documented stable branches as source refreshes, pin a full commit and regenerate the rpmx deterministic archive digest |
| python-pip | Track pip and each vendored source independently; re-evaluate vendor replacement commands and bundled metadata |
| Other patched recipes | Retain local patches and test them; require review for conflicts or removal |

Do not claim coverage from recognizing an upstream host alone. During rollout,
`audit` must enumerate all production recipes and link each enabled update configuration
to a passing resolver fixture. Source families above are design coverage, not
implemented resolvers.

The rpmx update implementation must first resolve edits into a candidate recipe,
then fetch from that candidate, then write the computed digests. Preserve comments
and unrelated fields. Match sources structurally rather than by digest-line
position. Validate the entire recipe bundle before publishing any file changes.
Included recipe files require a staged transaction, not independent writes that
leave half an update after failure. A dry-run downloads when necessary to compute
the actual diff, but writes no recipe files. `--no-fetch` cannot yield a verified PR.

Keep package-specific prep changes explicit. Bind known version assertions and
version-dependent paths to checked edits with expected old values. Do not replace
every old version in shell blocks. Do not let an agent silently rewrite build
commands, remove patches or change build dependencies. Unsupported preparation
changes produce a draft with the exact failing command and retained evidence.

Run `rpmx fetch`, `rpmx lint`, `rpmx plan` and `rpmx source` on the candidate.
Source verification must use the same root, patches and assembly implementation
as an actual build. Until pip's prep moves to source assembly through a separate
reviewed change, `rpmx source` alone does not validate its vendor replacements.
Run a build for this case, or report preparation as incomplete.
Validate all declared target architectures and matrix-dependent prep. A first
architecture result must not claim complete coverage of the others.

Only call locators mirrors when they identify identical bytes. Compute SHA-512
from the downloaded artifact. Also verify upstream checksums or signatures where
available, using reviewed trust configuration. Hashing an arbitrary response only
pins bytes; it does not authenticate the publisher. Retry lagging mirrors without
blocking an available canonical artifact; report missing mirror verification.
Never accept a changed digest at the same immutable URL/tag as an ordinary update.

## Latency and execution

Use a continuously running local process or a systemd timer with persistent state.
The unattended host can be a workstation or a dedicated machine. GitHub's
[schedule documentation](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)
allows delays and dropped jobs, so Actions cron cannot provide this latency target.
An external timer that merely dispatches a queued Actions job still has queue risk.

Budget the 15 minutes as an engineering target:

| Phase | Budget |
| --- | ---: |
| Publication visibility and polling | 2 minutes |
| Queue and artifact resolution | 1 minute |
| Fetch, rewrite and preparation | 8 minutes |
| Lint, commit and PR publication | 2 minutes |
| Retry margin | 2 minutes |

These are proposed budgets, not measured performance. Poll every two minutes
with bounded jitter included in that interval. Use bounded parallel checks,
conditional requests and per-host quotas. Keep prepared roots and rpmx binaries
warm; do not compile rpmx in every polling cycle. Isolate slow packages so a
large GCC download cannot block small updates. Measure a simultaneous release
burst before selecting worker and bandwidth limits.

Record upstream publication time, first observation, artifact readiness,
preparation completion and PR creation. Target p95 under 15 minutes and report
every breach. Missing or unreliable publication timestamps must remain unknown;
also report observation-to-PR latency. Track coverage, last successful poll,
queue age, draft failures and successful prepared PRs separately.

Artifacts sometimes appear after the announcement. Poll them again with bounded
backoff. Include that delay in release-to-PR reporting. Do not reset the clock at
artifact readiness. No tool can guarantee a prepared PR while upstream artifacts
or GitHub are unavailable. Report these cases as misses with evidence.

## PR lifecycle and unattended execution

Default to one PR per package, with paired variants in the same commit.
When updates require one transaction, let a maintainer group the verified
plans and rerun checks on the combined tree. Keep one commit per package.
Use a deterministic branch under `codex/`, keyed by package,
target version and source revision. Commit subjects follow
[`git-workflow.md`](git-workflow.md), for example `zstd: update to 1.5.8`.
Run `scripts/check-commits.sh` before pushing. Lint changed recipes locally.
Run `scripts/lint-all.sh` on the complete tree in PR CI. Do not merge automatically.

Persist work states from observation through plan, apply, verification and
publication. Recover after a crash by checking GitHub for the exact branch and
plan identity before creating another PR. Hold a local lock per package;
distributed execution needs a real shared lease store. File state is sufficient
for the initial single-host deployment. A failed package must not stop a batch.

Newer releases supersede pending work through an explicit status transition.
Do not rewrite branches with human commits. Rebase bot-only branches onto current
main and repeat checks. Use force-with-lease when updating them.

For a closed, unmerged PR, record the package, stream, version, source pin,
reason, reviewer and expiry of the hold. Apply it only to that exact target.
A new advisory or a severity increase overrides an ordinary hold. Alert
maintainers and queue a fresh assessment. Require a separate time-limited
decision for a security hold. Bind it to the advisory and assessed severity.
Reopen the assessment if the advisory or severity changes. Keep the
finding visible until remediation. Never bypass source verification.
Test expiry, a new advisory against a closed PR and a severity increase.

Recover missed events by comparing current recipes with the latest observations
on startup and at least every two minutes.

A PR body includes release evidence, old/new version and release, source/digest
changes, bootstrap changes, prep checks and outstanding build results.
After source authentication, preparation failures or skipped build checks
produce a draft. After successful preparation, open a normal PR.
Existing PR CI runs the full builds.

Use a repository-scoped GitHub App token for unattended publication. Local users
can use their existing GitHub authentication. Follow GitHub's documented
[workflow token behavior](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)
and verify that bot PRs start existing CI without manual intervention. Keep write
credentials out of the source-preparation runner. The publisher consumes a
validated diff and manifest from the trusted base checkout; it does not execute
code supplied by an upstream release or a generated branch.

## Integration with Eternal

- Budget active PRs against transaction capacity. Queue excess updates,
  prioritise security fixes and report queue delays against the same target.
  Reuse verified candidates only when the existing planner permits it.
- Follow [build transactions](build-transactions.md). The planner owns
  dependency resolution and rebuild decisions. Require RPM transaction
  and freshness checks on the current tree. Check the final RPM
  epoch-version-release ordering against published outputs on each target.
  Test upgrades from the previous repository and flag removed subpackages.
- Track merge and signed publication separately. Confirm the affected RPMs
  in published build state before marking a security fix as delivered.
  An advisory may require a backport, a vendored source refresh or an
  explicit consumer rebuild even without a new release. Report unsupported
  streams and expired holds for maintainer action.

## Delivery and acceptance

1. Implement source expansion and template-preserving bump in rpmx. Test
   literal recipes too. Update the Eternal pin in a separate reviewed PR.
2. Migrate a small set of recipes, one package per commit. Compare concrete
   names, URLs, commits, digests and extracted trees before and after migration.
   Test the OpenSSL example, a transformed tag and a version assertion.
   Verify locks, included files and SRPM round trips.
3. Plan for rebuilds. [The planner](../scripts/eternal_build/planner/inputs.py)
   hashes the entire recipe file, even opaque metadata. Stage annotations
   in small batches. Any future exemption for policy-only edits must preserve
   build selection for source templates, patches, tests and other build inputs.
4. Add the coordinator, configuration audit and offline replay. Run discovery
   without publication. Measure coverage, provider limits and burst latency.
5. Enable publication for a small set of verified Git releases. Add complex
   families only after their resolver and preparation fixtures pass.

Test a cold cache and a warm cache. For OpenSSL, assert the tag, commit,
archive digest and four-field diff. Test both legacy URL templates separately. Reject a stale
digest even if the old bytes remain cached. Test a moved tag, an unexpected
signer, a mismatched archive and a rewritten stable branch. Verify that
none can reach the publisher.

Acceptance tests must demonstrate a release becoming a changed recipe with
fresh digests and the correct release value. Check namespace preservation,
downstream schema errors, explicit opt-outs, defaults precedence and stale
configuration hashes. Verify that a worker reads only the requested package's
update configuration and the shared coordinator policy. Cover transformed tags, opaque PyPI
URLs, independent pip dependencies, a missing Bash patch, a glibc commit refresh,
an upstream repack, a mirror mismatch, patch conflicts and source assembly errors.
Interrupt a split update between file replacements. Verify that recovery
never publishes the partial result and recreates the complete candidate.
Also cover stale plans, no-op retries, duplicate events, a crash after push,
closed PR suppression, a human-edited branch and a newer release during work.

The complete flow must run locally with file state, fixture HTTP responses and
a fake publisher. A network-backed local run must exercise the same commands.
Live PR publication then verifies GitHub permissions and CI triggering. Scheduled
execution adds process supervision and credentials, with no extra update logic.
