# Rebuilding Eternal from Eternal RPMs

A rolling build starts from the published Eternal RPMs for its target architecture.
Each dependency wave replaces packages in that snapshot with the latest completed
candidates. A missing input must block the build. Adding a fallback distribution
would hide the missing dependency.

## Repository policy

- `profiles/native.profile.yaml` supplies the production compiler, C library,
  shell and build tools. Recipes add their own tools and headers.
- `profiles/compiler-policy.profile.yaml` supplies the shell and utilities that
  install the OpenSSF wrappers. It avoids a dependency on the wrappers themselves.
- `profiles/eternal.profile.yaml` supplies the distribution and installed tests.
  Acceptance uses the completed candidate repository.
- `profiles/bootstrap.profile.yaml` remains available to the initial ladder in
  `bootstrap/bootstrap.yaml`. No rolling recipe selects it.

The pinned Fedora container runs the resolver and installer outside the package
build root. Its RPM database does not supply build inputs. Replacing this
container and starting from an empty repository are separate projects.

## Check a recipe

Use the rpmx revision in `.rpmx-revision`. The following commands resolve all
build inputs and required source-test dependencies without executing a build.

```sh
for arch in x86_64 aarch64; do
  rpmx inputs packages/meson/package.yaml --arch "$arch" --output "out/inputs/meson/$arch"
done
```

Inspect the architecture record under each output's `inputs/` directory.
Check the origin of every package in the root, sysroot and test roots.
The repository ID must be `eternal`. During a transaction, that ID points to
the frozen repository view. The source worker transfers the input record and
its checked payloads to the native worker. Each native worker compares the
embedded RPM receipt with the locked build and sysroot checksums before it
exports any binaries. Source tests can use extra tools in separate roots.

The Python frontend uses the published Eternal 3.14 pip package to rebuild pip
for every supported interpreter. Meson also uses the versioned Eternal build,
setuptools, wheel and pip packages. The bzip2 link test needs PatchELF. For the
first build, accept bzip2 against the completed repository that includes the new
PatchELF candidate.

## Verify a generation

1. Run `./scripts/lint-all.sh`. The profile tests cover every production recipe
   and the installed-test profile.
2. Select every recipe with `./scripts/affected.sh --all --json` and use the
   [transaction workflow](build-transactions.md) to build both architectures.
   A successful input check only confirms that the resolver found the RPMs.
3. Run installed tests against the sealed candidate repository. Check
   `rpmx provenance <binary.rpm>` for complete roots and compare the consumed
   checksums with the corresponding input records. A package name or release
   suffix alone cannot establish its origin.
4. After promotion, repeat the full build with the new rolling generation.
   This checks that the new toolchain can rebuild its consumers and itself.

Optional GCC source suites still request DejaGnu, Expect and setup. These tools
need Eternal providers before those optional suites can run. Keep the same
repository policy when enabling them.
