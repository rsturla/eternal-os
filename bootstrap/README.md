# Bootstrap from RHEL 10

Run **Rebootstrap from RHEL** on `main` in GitHub Actions. Choose `plan` for
downstream resolution or `build` to attempt the builds. Neither publishes.

## Capture the seed

The `rhel-bootstrap` environment supplies `RHEL_ORG_ID` and
`RHEL_ACTIVATION_KEY` only to the capture step. Restrict the environment to
the main branch. Use an activation key with access to RHEL 10 BaseOS,
AppStream and CodeReady Builder for both architectures.

Before registration, capture uses the pinned rpmx to plan the selected
architecture offline. It combines each profile's install list, stage tools
and requirements from source assembly, build roots, sysroots, pipelines
and mandatory build tests that run on that architecture.
Only declared parent stages can supply local RPMs. Capture uses the Python
RPM bindings to check versioned requirements against their binary outputs
and explicit capabilities. DNF resolves the remaining
names and their dependencies. The stage builds still enforce versions.

The Go minimum-version check uses each recipe's compiler requirement.
The self-host stage's `replaces` mapping identifies the seed compiler.
Later builds can use compiler outputs from their declared parents.

When refreshing either client checksum list, keep the `# layout` marker
immediately above the filesystem RPM and `# release <key-path>` above the
release RPM. These client roles are independent of the build seed.

After a forced shutdown, check for stale registrations prefixed with `eternal-`.

## Run locally

Use a clean checkout and the pinned rpmx. Install Podman, bubblewrap, curl,
rpm2cpio, cpio, createrepo_c, Python 3.11 or newer, python3-rpm and PyYAML.
Supply both credentials through the environment for the capture command only.

```sh
make bootstrap-plan ARCH="$(uname -m)"
make bootstrap-seed
unset RHEL_ORG_ID RHEL_ACTIVATION_KEY
make bootstrap-build ARCH="$(uname -m)"
make bootstrap-next
```

Archive `bootstrap/.work/rhel/<arch>/` privately before you run
`make bootstrap-clean`. Keep an independently authenticated copy of
`SHA512SUMS`. To reuse a snapshot, restore that directory in a clean checkout
and compare the checksum file with the authenticated copy. Skip the capture
step. Retain the source archives, git revision, rpmx binary and resolver
image separately. Upstream servers can remove files.

## Discover downstream packages

Run `make bootstrap-distribution` after the explicit stages to attempt a
distribution build. Use a clean checkout for each run. The driver gives
each run a separate rpmx cache. A reused root can otherwise reference an
older RPM with the same name and version at the same path.

Read `bootstrap/.work/downstream-plan/<arch>/initial-0/wave.json` for the plan.
Build runs write each wave under `bootstrap/.work/downstream/<arch>/`.
`missing` lists absent capabilities. `unresolved` records resolver diagnostics.

## Publish the first self-hosted tool

Use two separate changes to main. The first change adds the bootstrap
recipe under `packages/<name>/`. It builds one executable RPM from the
upstream release archive with the generated sources. Its package-local
`rhel.profile.yaml` uses Red Hat's public RHEL 10 UBI repositories. No
subscription credentials or private seed artifacts enter PR jobs.

Before review, resolve both architectures with `rpmx inputs`. Verify each
payload against its SHA-512 checksum and Red Hat signature using the release
key from the pinned Red Hat release RPM in `bootstrap/seeds/`. For each
architecture, record the SHA-256 digest of the sorted `payloads` strings
joined by a newline, without a trailing newline, in `rhel-inputs.json`.
A repository update that changes the inputs requires fresh verification.

The normal transaction builds both targets and tests the installed tool
against Eternal. Release checks the pins against the embedded RPM receipts
and rejects a seed if the name or source already exists on either architecture.
Seeds follow rolling’s signing policy. An unsigned repository can accept an
unsigned seed. A signed baseline requires a signing key and complete evidence.
Look for the package under `rhel_seeds` in the rolling `build-state.json`.
Only the built tool enters rolling. The RHEL
dependency RPMs stay in the build root.

After that publication, replace the temporary recipe with the native Git
recipe in a second change. Remove its local profile and pins, increment the
release and use the published tool as a build dependency. Release removes
the seed marker when it replaces the RPM. Keep the archive recipe under
`bootstrap/recipes/` for clean RHEL rebuilds. The separate **Rebootstrap
from RHEL** workflow still only produces evidence.
