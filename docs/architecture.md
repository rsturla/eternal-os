# Architecture

Eternal Linux is a package-first distribution. Packages are the product; images
are a view of a package set. Nothing in the repository is a hand-maintained
root filesystem.

```text
package.yaml + profile + sources
        |
        v
   rpmx build  ->  signed RPMs + SRPMs + SBOMs
        |
        v
  repodata (object storage) ->  dnf install --installroot  ->  OCI image (separate pipeline)
```

## Building blocks

| Concern | Owner |
| --- | --- |
| Rolling package recipes | `packages/<name>/package.yaml` |
| Bootstrap recipes | `bootstrap/recipes/<name>/package.yaml` |
| Bootstrap ladder | `bootstrap/bootstrap.yaml` (stages, roots, seed mapping) |
| Build roots | `profiles/native.profile.yaml` (toolchain) |
| Distribution repositories | `profiles/eternal.profile.yaml` |
| Package repository | S3-compatible object storage, `https://packages.eternal.sturla.tech/` |
| Images | A separate image pipeline, outside `release.yml` |
| CI/CD | `.github/workflows/` |

`rpmx` always produces a native SRPM first. `rpmx rebuild <srpm>` can reproduce
a binary without this checkout, which is what makes an archived SRPM a real
release artifact.

## Bootstrap versus distribution

The [self-hosting procedure](self-hosting.md) starts each rolling build from
the prior published Eternal generation. The native build profile and the
distribution profile each expose only Eternal. All production recipes share
the native build profile.

The native profile installs `eternal-baselayout` so source tests can resolve
`localhost` on IPv4 and IPv6. The package also supplies common service and
protocol names. These local lookups need no external network access. The
installed system receives the same files through `eternal-base`.

The [bootstrap ladder](../bootstrap/README.md) uses signed RHEL 10 seed RPMs. The resolver and
installer still run in a pinned Fedora container outside the build root.

Installed RPM package state lives in `/usr/lib/sysimage/rpm`. The `rpm-libs`
package owns the shared macro, platform and rpmrc configuration, including this
database path. RPM command-line tools and library consumers therefore use the
same database as the assembled root.

The ladder's `replaces` map connects a seed name to its Eternal replacement.
The replacement must provide the capability requested by seed consumers.

Bootstrap recipes are a separate definition, not normal recipes with bootstrap
flags. They can carry a different epoch, release, source timestamp, build root
and build-tool list. A recipe graduates to `packages/` when the self-hosted
root can build the rolling package.

## Release channels

The rolling repository is laid out as `<releasever>/<basearch>`, with a
parallel archive at `archive/<basearch>`:

```text
https://packages.eternal.sturla.tech/rolling/x86_64/
https://packages.eternal.sturla.tech/archive/x86_64/
```

Eternal is a rolling distribution, so `releasever` is literally `rolling`.
Every push to `main` replaces the `rolling` repository at that path. A second,
disabled-by-default `archive` repository keeps every historical EVR so users can
pin or downgrade without losing the package set that was current at the time:

```console
dnf --enablerepo=eternal-archive install foo-<version>
dnf --enablerepo=eternal-archive downgrade foo
```

Packages that rebuild in a release run get `+build<Unix timestamp>` appended to
their release, so a dnf client sees a newer NEVRA. The planner increments the
counter for each wave. Unchanged packages keep their previous NEVRA.
Image composition is a separate pipeline and is not part of `release.yml`.

Release identity lives in `packages/eternal-release`:

- `/etc/os-release`, `/etc/system-release`, `/etc/redhat-release`;
- `/etc/yum.repos.d/eternal.repo`;
- the `system-release` provides and the obsoletes that replace the bootstrap
  release package.

## Images

An image is a package set, not a Dockerfile, and the set is the `eternal-base`
recipe, so an image definition is a recipe review. Composition lives in a
separate repository: it installs `eternal-base` from a published package
repository, so every image is a function of a specific repository state and
never of a branch checkout. A bad package cannot reach an image before it
reaches the repository.

This repository stops at the published repository. OCI import, tags and
manifest lists are not part of `make` or of `release.yml`, so nothing here needs
`podman` for image work.

## Pipeline

Local and hosted transactions use `scripts/eternal-build`. The CLI translates
arguments into requests for the shared Python application. GitHub Actions
handles worker dispatch, artifact transfer, status reporting and secrets.

`ci.yml` runs on pull requests and on demand:

- check the commits against the conventions in
  [`git-workflow.md`](git-workflow.md) (`scripts/check-commits.sh`);
- type check the application with `mypy` from the repository root, run the Python tests and lint every recipe with `rpmx lint` (`make check` also runs pre-commit);
- the shared setup action caches rpmx by pinned revision and runner
  architecture;
- the transaction planner checks all selected recipes against one frozen
  repository. Recipes whose inputs resolve on both architectures can join
  the first wave unless a published RPM needs a provenance repair. Each
  package shares one SRPM across native workers.
- after each wave, the planner compares changed providers with the inputs each
  consumer used. It orders any repairs by build dependencies and checks that
  they resolve against the new snapshot. Cycles can repeat up to the wave limit.
- once all builds settle, installed-package tests use the completed candidate
  repository. Export follows only after every acceptance job passes.

The Actions adapter dispatches each wave and reports the whole transaction as
one `RPM transaction` status on the PR. The local adapter uses the same planner,
package commands and artifact format. See [build transactions](build-transactions.md)
for the commands, state format and test cases.

`release.yml` runs on `main`, on `v*` tags and on demand:

1. Locate an accepted PR candidate whose source tree matches the release.
   A successful empty transaction skips publication.
2. Verify the candidate, restore unchanged baseline RPMs, and prepare the
   release directory with `eternal-build publish`. Signed releases also carry
   a signed inventory of build evidence.
3. Confirm that main still points to the release commit, publish `rolling` and
   append the new RPMs to `archive` in S3-compatible object storage.

The archive publisher reads its previous index and referenced metadata from
object storage. `mergerepo_c` merges those records with the new rolling
metadata, so historical RPMs never need a local copy. It retains old EVRs,
groups, and advisories, then signs the merged index with GnuPG. Publication
runs one at a time across all refs. Manual publishers must use the same
single-writer policy.

Image composition is a separate pipeline. It consumes the published package
repository; it is not a step in `release.yml`.

### Incremental model

`affected.sh` selects recipe changes for a PR. The planner resolves inputs
against a frozen repository, verifies each completed wave and compares the
resulting interfaces with each consumer's recorded inputs. The exact lock
and RPM checksums travel with the candidate. Signed generation evidence
preserves the inputs needed for later decisions across releases.

For each frozen wave the planner builds one in-memory dependency index per
architecture. It groups published RPMs by source and maps each capability to
its providers. The planner keeps binary names so repository exclusions still
apply. It follows reverse dependencies from candidate providers to consumers,
then compares each consumer's recorded view. Removed outputs and runtime
requirements can trigger repairs. Neither determines build order.

The first wave tries every selected recipe unless a provenance repair requires
provider ordering. For ordered waves, the scheduler uses build inputs and
explicit policy rules. It groups cycles with two iterative graph traversals
(Kosaraju's algorithm). A group can proceed when all its outstanding providers
belong to the group. Each recipe must still pass rpmx resolution on all targets.
The planner recreates the indexes from each new snapshot. Git, checkpoints
and published metadata contain no generated index.

The standalone `build-all.sh` helper uses local recipe stamps. Use the
transaction path for dependency repairs, whole-repository acceptance and
publication. The [transaction guide](build-transactions.md) describes the
rebuild rules, evidence checks and recovery procedure.

The image package set is the `eternal-base` recipe, consumed by the image
repository. An image is built from a published repository, so a bad package
cannot slip into an image before the repository is published.

### Remote execution

The worker boundary separates networked source preparation from binary
rebuilds. A future remote executor such as Buck2 could consume the same
verified bundle and locked input archive. Workers would still need the
namespaces that rpmx uses to run build steps. Before changing executors,
verify those privileges and the artifact transfer cost on the target runners.

## Roadmap

1. Add `eternal-keys` once a signing key exists (see `docs/signing.md`).
2. Verify successive generations with the full distribution rebuild.
3. Replace the resolver container after Eternal supplies its tools.
4. Add an `eternal-minimal` image and an `eternal-devel` image built from the
   same repository.
5. Add an ISO or bootable container image once the package set can boot.
