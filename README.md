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
- [See who plans, builds, verifies and publishes RPMs](docs/build-transactions.md#who-decides-what-runs)
- [Develop the build coordinator](services/coordinator/README.md)
- [Run a native transaction or recover a release](docs/build-transactions.md)
- [Bootstrap from RHEL](bootstrap/README.md)
- [Sign a repository and rotate keys](docs/signing.md)
- [Run the native integration suite](tests/fixtures/build-waves/README.md)
- [Reproduce planner evidence](tests/fixtures/planner/README.md)

[MIT license](LICENSE)
