# Eternal OS

Eternal Linux is a rolling RPM distribution for x86_64 and aarch64.
The [rolling repository](https://packages.eternal.sturla.tech/rolling/)
supplies RPMs for fresh minimal container builds.
The [eternal-base](packages/eternal-base/package.yaml) metapackage defines the base system.

On Linux, install Rust, Python 3 with PyYAML, pre-commit, Podman, Bubblewrap,
DNF 5 and tar. Run `make bootstrap` to install the pinned rpmx, then
`make doctor` and `make check`. Run `make help` for build targets.

For new recipes, prefer the upstream Git release tag. Record the tag,
pin its full commit and verify the SHA-512 digest of the rpmx archive.
Document why a release archive is necessary if the Git source cannot build.

- [Check commits and pull request titles](docs/git-workflow.md)
- [See who plans, builds, verifies and publishes RPMs](docs/build-transactions.md#who-runs-the-next-wave)
- [Develop the build coordinator](services/coordinator/README.md)
- [Review the proposed build pipeline and capacity plan](docs/pipeline/README.md)
- [Run a native transaction or recover a release](docs/build-transactions.md)
- [Bootstrap from RHEL](bootstrap/README.md)
- [Sign a repository and rotate keys](docs/signing.md)
- [Run the native integration suite](tests/fixtures/build-waves/README.md)
- [Reproduce planner evidence](tests/fixtures/planner/README.md)

## Recipes that need release archives

- `docbook-style-xsl` ships the Slides and WebHelp files. Rebuilding them
  from Git requires Trang and Java tooling that the build root lacks.
  [Wolfi's build](https://github.com/wolfi-dev/os/blob/9ab52e8a8964b8331f6fdd38193d4547949a536c/docbook-xml.yaml#L352-L387)
  generates the other stylesheets and omits those two directories.
- `libidn2` needs `gengetopt` to generate its command-line parser.
  Building that tool from Git requires `gengen` and an existing
  `gengetopt` executable. Neither is packaged here yet.
- `lua-5.4` installs the Lua compiler and manual pages. The upstream Git
  tree for 5.4.9 omits `luac.c` and the manual pages.

[MIT license](LICENSE)
