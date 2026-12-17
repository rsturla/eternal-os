# Container image pipeline

Proposal for Linux application and base images. This document describes
future interfaces. The RPM release workflow can continue to publish packages
even if the image registry is unavailable.

**Build each distinct package set and runtime configuration once per
architecture. Test those exact bytes. Publish tags as references to the
tested multi-architecture index.** A change to the meaning of `latest`
should require a review and a registry update, with zero builds.

## Image definitions and tooling

Use declarative `image.yaml` files. The first version has no Containerfiles
or arbitrary build steps. A small repository tool expands variant paths,
checks Git locks, coordinates existing tools and records release evidence.
rpmx resolves dependencies during lock updates. DNF 5 installs the reviewed
RPMs offline. Buildah imports the assembled root from scratch, applies OCI
configuration and writes the image. Podman runs the tests.

This makes the complete package request visible before a build starts.
A Containerfile with arbitrary `RUN` instructions could install software
outside the reviewed lock. Package extra files, users and setup in RPMs.
If a use case requires custom build steps, review that requirement before
extending the schema.

## Choose the base packages and user

A metapackage is a dependency list that DNF can install. It contributes
no parent OCI layer. The [Eternal base](../packages/eternal-base/package.yaml)
provides an interactive system. Similarly, [Wolfi base](https://github.com/wolfi-dev/os/blob/main/wolfi-base.yaml)
requests BusyBox and APK, while [Wolfi baselayout](https://github.com/wolfi-dev/os/blob/main/wolfi-baselayout.yaml)
provides layout data and requires a CA bundle.

- Runtime paths start with `basesystem` (which pulls in `eternal-baselayout`),
  `eternal-release`, `ca-certificates-bundle` and `tzdata`. Require the
  application to run without a shell, DNF or the RPM CLI. DNF runs outside
  the image. If a dependency pulls in forbidden tools, fix the package
  split before release. Never delete tracked files after installation.
- The reserved `dev` path component adds `eternal-base` to this request.
  All its descendants get Bash, DNF5 and RPM. Validate tag assignments
  so a default runtime alias cannot accidentally publish a dev image.
  Determine policy from the path, independently of the public spelling.
- Default to numeric `65532:65532` for both policies. Set an application
  account when it needs a named user, home or specific ownership. Provide
  these through RPMs. Verify nonzero effective UID and GID at runtime.
  Root requires a target-specific, owner-approved, expiring exception
  with a reproducer and evidence that narrower permissions cannot work.
  Never inherit exceptions. Installing packages in dev requires an
  explicit administrative invocation, independent of the default user.

## What maintainers edit

Store one definition per destination under `images/<namespace>/<name>/image.yaml`.
A shared `images/defaults.yaml` sets the registry, allowed namespaces, base
packages, architectures and common test policy. The directory determines
the destination. For example, `images/something/lua/image.yaml` owns
`quay.io/something/lua`. Provision repositories and robot access separately.

```yaml
schema: 1
streams:
  "5.4":
    packages: [lua-5.4]
    entrypoint: [/usr/bin/lua5.4]
    user: "65532:65532"
    tests:
      - args: ["-e", "assert(_VERSION == 'Lua 5.4')"]
    variants:
      runtime: {}
      dev:
        packages: [lua-5.4-devel, gcc, glibc-devel, pkgconf]
        tests:
          - command: [/usr/bin/test, -f, /usr/include/lua.h]
tags:
  "5.4": [ "5.4", runtime ]
  "5.4-dev": [ "5.4", dev ]
  latest: [ "5.4", runtime ]
  dev: [ "5.4", dev ]
```

The examples show selected checks. Each image also requires the complete
[functional suite](image-testing.md) under its tests directory.

Each stream lists the exact binary package names that implement it. A
stream name alone imposes no version constraint. Check the version at
runtime. Keep older streams installable in rolling with versioned RPMs.
If a stream can no longer resolve, report it and hold its last release.

### Nested variants

A variant can contain its own `variants` map at any depth. A tag selects
a path whose first element is the stream. For example, this illustrative
Java toolchain uses placeholder RPM names.

```yaml
schema: 1
streams:
  "2":
    packages: [app-2]
    entrypoint: [/usr/bin/app]
    user: "65532:65532"
    variants:
      runtime: {}
      dev:
        packages: [app-2-devel]
        tests:
          - command: [/usr/bin/app, check-dev]
        variants:
          openjdk:
            packages: [openjdk-21-devel]
            tests:
              - command: [/usr/bin/app, check-jdk, openjdk]
          temurin:
            packages: [temurin-21-devel]
            tests:
              - command: [/usr/bin/app, check-jdk, temurin]
tags:
  "2": ["2", runtime]
  "2-dev-openjdk": ["2", dev, openjdk]
  "2-dev-temurin": ["2", dev, temurin]
  latest: ["2", runtime]
  dev: ["2", dev, openjdk]
  dev-openjdk: ["2", dev, openjdk]
  dev-temurin: ["2", dev, temurin]
```

Here `dev` supplies shared tools and tests. The public tag `:dev` selects
OpenJDK by explicit choice. To publish the parent itself, point a tag at
`["2", dev]`. Never split tag names on hyphens. The path distinguishes
a single variant named `dev-openjdk` from a child named `openjdk` under `dev`.

Start with the selected base packages. Walk from the stream through the selected path.
Append packages and tests at each step. Run all inherited tests against
the final image. The nearest explicit value wins for each runtime field,
including entrypoint, default arguments, user, environment and working
directory. Replace each field in full. Enforce the user policy on the final value. Keep files and setup logic in reviewed RPMs.

Only tagged paths produce targets. An untagged parent contributes defaults
without a separate build. Resolve the combined package request once per
architecture. These layers describe configuration inheritance. They do
not require intermediate OCI images or separate filesystem layers.
A change to shared dev packages affects both JDKs. A Temurin test edit
rechecks only the Temurin branch. Never generate missing combinations.

| Public contract | Declared targets | Tags per target |
| --- | --- | --- |
| Versions only | 1/runtime, 2/runtime | `1` and `2` respectively |
| Variants only | rolling/runtime, rolling/dev | `latest` and `dev` respectively |
| Both, with dev only on 2 | 1/runtime, 2/runtime, 2/dev | `1` • `2`, `latest` • `2-dev`, `dev` |

Require quoted numeric strings and reject duplicate YAML keys, unknown
fields, invalid names, unresolved paths and untagged leaves. Reserve
`release-*` for the publisher. Validate ownership across the entire catalog
on every PR. Show added, moved and retired tags in the PR summary.
Never infer a default from version ordering. To change the default, edit
the tag map. Removing a tag stops updates. Deletion requires a separate
retirement operation with a list of affected consumers and a notice period.

## Freeze the RPM inputs

Use the [RPM publisher](build-transactions.md) as the upstream boundary.
It uploads the rolling build manifest last. After successful publication,
save a signed, content-addressed snapshot descriptor with the manifest
digest and the metadata digests for both architectures. Retain the matching
metadata and a map from every RPM checksum to its archive object. Write
the descriptor before releasing the bucket writer lock. This snapshot
export is new work. Never solve against a moving rolling URL during a run.

The image planner verifies the descriptor with a pinned Eternal key and
checks the signed inventory against the metadata. Require signed publication
for production. Check each downloaded RPM against that inventory. The
[signing policy](signing.md) must account for retained RPMs that lack
individual signatures. Reject unsigned snapshots, mixed generations,
missing objects and checksum failures. Use only the selected Eternal
inventory, with weak dependencies disabled and no bootstrap or host repos.

## Lock each image before building

Use [RPM lockfiles](image-lockfiles.md) for every target architecture.
Commit the complete locks beside each image definition. Review changes to
direct and transitive dependencies in a PR. A new signed RPM snapshot
triggers a lock update proposal. Only a merge can change release inputs.

## Decide what to build

Keep two operations separate.

- **Refresh** on snapshot export or an explicit maintainer request.
  Resolve against the selected signed snapshot and propose Git changes.
  Recheck all distinct requests when metadata changes because a new
  provider can replace an existing one. Share resolution results across
  identical requests. A scheduled reconciliation catches missed exports.
- **Release** from the latest merged main commit when definitions, locks
  or image tools change. Reconcile missed commits on a schedule. Assign
  a monotonically increasing generation to the selected commit. Never
  replace a reviewed lock with a fresh solve at release time.

For each release plan, follow these steps.

1. Expand definitions and verify the committed locks for each path and
   platform. Sign the mapping from targets to Git commit, lock hashes and
   snapshot digests. Fail if a required lock is missing or inconsistent.
2. Hash the ordered transaction, architecture, effective OCI configuration,
   base policy and pinned composition tools. Reuse a verified manifest by
   this key. Exclude aliases, unrelated RPMs and the global generation.
   Keep source revisions and snapshot IDs in release evidence outside the
   image. Equal keys across repositories can share a build.
3. Expand the [functional release tests](image-testing.md). Test edits
   invalidate results independently. Recheck current vulnerability policy
   before promotion even on build cache hits.
4. Compare the desired tag map with the last successful publication and
   registry state. Queue only missing builds, checks and writes. Record a
   reason for each action. A cache miss costs work, never skips a check.

For example, a change confined to Lua headers should rebuild only dev
targets whose transactions changed. A glibc update can invalidate most of
the catalog. Keep a reverse RPM-to-target index for impact reports.

## Bound the work

Add `scripts/eternal-image` with `lint`, `plan`, `lock`, `build`, `test` and
`promote` commands. Local runs and Actions consume the same plan and
locks. A developer can select one repository, stream, variant path and native
architecture and stop after testing a local OCI layout.

Use one image workflow with a fixed number of native workers per
architecture. Store plan shards, verified copies of Git locks, OCI blobs
and results in object storage by digest. Pass plan IDs through Actions. Extend the
[coordinator](../services/coordinator/README.md) with separate image state.
It leases bounded batches to workers, renews leases and requeues expired
work. Accept results only for the active lease and expected key. Workers
drain batches until their time budget ends. Dispatch another bounded run
if work remains. Limit concurrent downloads and pushes per registry.
Retry transient errors with backoff and a cap. Surface permanent failures
per target and let unrelated repositories proceed.

At 5,000 repositories with two streams, two variants and two architectures,
a cold plan has up to 40,000 platform builds before reuse. With 20 workers
per architecture and 10 builds per batch, that means 4,000 batches shared
by 40 workers. Aliases add no builds. Measure queue age, solve time, cache
hits, bytes transferred and time to publish a common security update.
Tune concurrency from these measurements.

## Build and test

Run PRs without signing or registry write access on disposable workers.
Verify the recorded signed snapshots. Run the complete suite for every
affected target on both native architectures. Include every affected
target even for catalog-wide changes. RPM-only PRs keep the
existing RPM checks. A lock update PR tests newly published RPMs. Production
workers consume only trusted plans and artifacts.

1. Fetch the locked RPMs. Install into an empty root offline with DNF 5.
   Compare the installed inventory with the lock. Preserve the RPM database
   and licenses. Remove caches and machine-specific state. Reject unexpected
   credentials and host files. Run scriptlets inside an isolated worker.
2. Export a single layer with stable ordering, timestamps and ownership.
   Preserve capabilities and links. Apply the effective OCI configuration.
   Map x86_64 to linux/amd64 and aarch64 to linux/arm64. Generate an SPDX
   SBOM from the installed inventory and record the platform manifest digest.
3. Load the layout into Podman and verify its manifest digest. Check release
   identity, architecture, user, default process and package contents.
   An `args` test uses the entrypoint. A `command` test replaces it.
   Expect zero exit status unless the test declares a specific failure.
   Enforce the [functional release gate](image-testing.md#enforce-the-gate).
4. Scan each digest with a pinned scanner and record the database revision.
   Block on scan failure or a policy violation. Require an owner, reason
   and expiry for exceptions. Rescan released digests on a schedule and
   report affected tags to the package maintainers.

## Release and recover

A protected publisher owns all public tag writes. Workers have no release
credentials. Use a separate OCI signing identity from the RPM release key.

1. For each target, require passing evidence for both platforms. Copy the
   manifests and layers to the destination by digest. Assemble the OCI
   index in a fixed platform order. Fetch it back and verify the index,
   both child digests and platform selection with native pulls. Run the
   complete functional gate against those pulls before any public tag write.
2. Sign the index with Cosign. Attach the platform SBOMs and provenance
   linking the index to the locks, source, tools, snapshots and test results.
   Verify the signatures and evidence before exposing a release tag.
   Retain `release-<index-sha256-hex>` as a write-once reference. Consumers
   that require exact bytes should pin `repository@sha256:…`.
3. Serialize promotions per repository through one publisher. Require all
   targets in its desired map to be ready. Recheck the generation under
   the lock. Discard superseded work. Journal the old and desired tag
   digests before writing version tags, then floating aliases. Read each
   tag back. Record completion only when the whole map matches.
4. Registry writes span multiple requests. Readers can see a partial
   update. After interruption, compare each tag with the journal and
   resume missing writes under the same lock. Stop on unexpected third
   values. Resolve an incomplete journal before the next promotion.
5. For rollback, pause automatic promotion for that repository. Restore
   the previous verified map through the same publisher and record the
   operator and reason. Resume after a reviewed fix. Retain all referenced
   digests, evidence and snapshots through the rollback window. Garbage
   collect only unreferenced objects after that window.

## Rollout and acceptance

- Start with Lua runtime and dev in a disposable namespace. Test schema
  errors, nested inheritance, parent tags, sparse combinations, alias moves,
  provider changes and cache keys
  with fixtures. Confirm that a tag-only change reuses the index.
- Exercise both native runners. Corrupt an RPM, fail one platform test
  and expire a lease. Verify that no failed target reaches a public tag.
  Interrupt promotion between aliases, retry, replay an old generation
  and roll back. Verify the final map by pulling every tag.
- Run a synthetic 5,000-repository plan and a shared dependency rebuild.
  Check bounded worker counts and recovery after a coordinator restart.
  Measure throughput before enabling automatic releases in batches.
- Before production, select the Quay namespace, test repository permissions
  and signature storage, set the scan threshold and agree on retention
  and a security update deadline.
