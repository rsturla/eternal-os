# Bootstrap from RHEL 10

Run **Rebootstrap from RHEL** in GitHub Actions on `main`. The workflow starts
a fresh native runner for each architecture. It builds Make, Coreutils, Patch and two
Go streams. It does not publish packages or use a previous Eternal repository.

The default `plan` run also resolves the first downstream wave. Select
`build` to attempt the downstream builds. Neither mode publishes a release.
The current ladder still needs providers to complete the distribution.
For example, the signed seed has GCC but lacks a C++ compiler.
The workflow uses one hosted job per architecture. Large builds can exceed
the six-hour job limit.

## Capture the seed

The `rhel-bootstrap` environment supplies `RHEL_ORG_ID` and
`RHEL_ACTIVATION_KEY` only to the capture step. Restrict the environment to
the main branch. Use an activation key with access to RHEL 10 BaseOS,
AppStream and CodeReady Builder for both architectures.

The capture script checks the SHA-256 of each subscription client RPM against
`seeds/client-<arch>.sha256`. The client uses public Red Hat UBI packages.
Those packages stay in a temporary directory outside the build roots.
The script registers a temporary system and clears its release preference.
This lets a key with a different release preference access RHEL 10.
It downloads the requested RPMs and their required dependencies from the three
RHEL repositories. It checks signatures with the Red Hat release keys from
the pinned client. It unregisters the system on exit. After a forced runner
shutdown, check for stale registrations with the prefix `eternal-`.

The workflow saves the seed checksums, stage plan, inventories, root locks,
build reports, SBOMs and Eternal RPMs. It never uploads the RHEL RPMs or the
registration directory. A new capture can select newer Red Hat packages.

The snapshot contains the union of the RPMs needed by the stages. Each build
installs only its own dependencies. Make needs the C toolchain and basic
shell tools. Coreutils adds development headers. Only the first Go build
requests the Red Hat Go compiler. Eternal builds Patch from source.
Review `first_use` in the inventory to see when each RHEL package enters
the build. The subscription client is separate from these counts.

## Follow the stages

| Stage | Recipe directory | Tools from previous stages |
|---|---|---|
| `make-seed` | `bootstrap/recipes/make` | None |
| `utilities` | `bootstrap/recipes/coreutils` | Make |
| `patch` | `packages/patch` | Make and Coreutils |
| `go-seed` | `bootstrap/recipes/golang-1.26` | Make, Coreutils and Patch |
| `go-selfhost` | `packages/golang-1.26` and `golang-1.27` | Make, Coreutils, Patch and Eternal Go 1.26 |

The stage profile overrides each recipe's standalone profile. The driver
adds a local repository for each stage in `inputs`. Only completed stages
can supply RPMs. Each recipe in a stage sees the same set of repositories.

`replaces` maps an Eternal output to one or more seed package names.
The driver excludes those names from the RHEL repository. For example,
the `patch` stage excludes both `coreutils` and `coreutils-single`.
The Eternal Coreutils RPM provides both names. A dependency on either
name can therefore select the local RPM.

An exclusion cannot change RPM metadata. When a dependency keeps its old
name, the replacement must provide that capability and satisfy its version
constraint. When the build command changes, use an explicit recipe dependency.
For example, the first Go recipe requests `golang-bin` and runs `go`.
Both production recipes request `golang-1.26` and run `go-1.26`.
The last stage hides RHEL's `golang-bin`. A missing provider stops resolution.

Make and Coreutils use the same build steps as their production recipes.
Their standalone profile and installed tests differ. The Go bootstrap
variant also changes the compiler dependency, command, release and
co-installation test. Both ladders use these three bootstrap variants.

## Change the supported Go streams

Use RHEL Go as the first compiler. The [Go source guide](https://go.dev/doc/install/source)
describes the minimum compiler policy. Check the exact patch version too.
Before compilation, the driver fetches the pinned Go sources with rpmx.
It compares each archive's `minBootstrap` in `src/cmd/dist/buildtool.go`
with the compiler provided by RHEL or a parent stage. Inspect
`go_compilers` in the generated plan for each comparison.

When streams change, select one seed recipe that can build the production
streams. Update the production compiler dependencies and commands together.
If the RHEL compiler is too old, use a newer signed RHEL compiler or
add a reviewed intermediate recipe and stage. Declare its output as an
input to the next stage. Remove the intermediate stage when RHEL can
build the required compiler directly. Keep `GOTOOLCHAIN=local` so Go cannot
download another compiler.

## Run locally

Use a clean checkout and the pinned rpmx. Install Podman, bubblewrap, curl,
rpm2cpio, cpio, createrepo_c, Python 3.11 or newer and PyYAML.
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

The driver reads the production catalogue from the transaction planner.
It constructs a local repository from the seed and verified outputs.
The latest stage for a given recipe supersedes earlier stages. Same-name
Eternal RPMs and the manifest's exclusions remove seed providers.
The driver checks declared build capabilities, then runs `rpmx inputs`
to check versions, conflicts and transitive dependencies. Only the next
wave sees outputs from a completed wave.

Read `bootstrap/.work/downstream-plan/<arch>/initial-0/wave.json` for the plan.
Build runs write each wave under `bootstrap/.work/downstream/<arch>/`.
`missing` lists absent capabilities. `unresolved` records resolver diagnostics.
A wave with pending recipes and no ready recipe stops the run. Other errors
stop it immediately. For example, `scdoc` can build before `rpm`.
RPM still needs CMake, a C++ compiler, Python and library headers.
DNF5 needs `rpm-devel`.

After the initial pass, the native pass starts with no RHEL repository
and rebuilds every production recipe. Full installed acceptance and signing
remain separate release steps. A successful plan does not certify a release.

## Check the build

`bootstrap.yaml` defines the stage order, replacements and allowed inputs.
The driver reads the rpmx plan and runs `rpmx build` for each recipe.
The pinned `rpmx bootstrap build` omits the RPM database digest from stage
locks. The ordinary build path records and checks that digest.

Each recipe gets a new profile with the local seed and its declared parent
repositories. The driver checks source and test locks and each binary RPM's
build receipt against the allowed SHA-512 checksums. It indexes a stage only
after those checks pass. Inspect `.work/rhel-build/<arch>/inventory.json`
and use `rpmx provenance <rpm>` to follow an input back to its producer.

The Fedora resolver and installer run outside the build root. rpmx requires
the DNF 5 transaction export option `--store`. RHEL 10 DNF 4 lacks this option.
The host, resolver, rpmx, client locks and recipe sources remain trusted inputs.
A receipt alone cannot prove source integrity or reproducibility.

The historical Fedora ladder remains available with
`make bootstrap-plan BOOTSTRAP=bootstrap/fedora.yaml`. It uses published
Eternal RPMs. A RHEL failure never selects this ladder.
