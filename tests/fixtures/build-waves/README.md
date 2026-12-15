# Dependency wave integration tests

Run on a native x86-64 or aarch64 Linux host with the pinned rpmx, rootless
Podman, Bubblewrap, Python with PyYAML, Git, `rpm2archive`, `readelf` and the RPM repository tools:

```sh
RUN_RPM_INTEGRATION=1 python3 -m unittest discover -s tests -p test_build_waves_integration.py -v
```

Set `RPMX` to select the rpmx executable. Set `RPM_WAVE_TEST_OUTPUT` to a new,
absolute directory to retain all evidence. Otherwise temporary files are
removed when the tests finish. Initial toolchain resolution needs the Eternal rolling
repository and the pinned builder image. The RPM fixtures use temporary local
repositories and do not publish anything.

For an offline toolchain mirror, set `RPM_WAVE_TOOLS` to a directory with
an indexed repository per architecture including the static C library and compiler closure.

## Parallel runs and reuse

To run the same scenarios as CI with two isolated workers, use

```sh
export RPM_WAVE_CACHE="$HOME/.cache/eternal-wave-tests"
RUN_RPM_INTEGRATION=1 python3 tests/run_build_waves.py --jobs 2
```

Use one to four workers. Each scenario gets a private rpmx cache and a separate
fixture checkout. A failure or skip fails the run. The command prints elapsed
time for setup and each scenario. Use the serial unittest command above to
debug an individual test with the same setup.

Each run resolves the compiler and test tools against current metadata.
Only RPMs matching the resolved checksums enter the local tool repository.
The runner can reuse the four old fixture builds when the generated Git tree,
tool repository, architecture and rpmx executable match. It checks the saved
file inventory and asks the production planner to verify the RPMs and assemble
the published repository again. All scenarios still run against that baseline.

Use a trusted cache directory dedicated to these tests. A lock prevents two
runs from replacing the same architecture's mirror. Omit RPM_WAVE_CACHE for a
cold run. Keep RPM_WAVE_TEST_OUTPUT separate and use a new directory each time.

Pull requests and manual runs execute the full suite. After relevant changes
land on main, a push runs only `--prepare-only` to populate the shared cache.
Only main saves tool payloads and baseline evidence. Build roots, per-wave
input archives and scenario results stay out of that cache.

## Native batch recovery

The unchanged four-package scenario prepares all four sources against the
same frozen snapshot. The first attempt loses access to the third source.
The verifier checks the two completed targets. A second assignment gets a
fresh cache and only the two remaining targets. The planner then advances
once and runs acceptance on the complete repository.

Inspect `parallel/.work/batch-report.json` for preparation time, the assigned
and verified packages, measured seconds per attempt, archive sizes and the
unique payload bytes. Each attempt needs its own downloads. The unique byte
count measures the shared store across the whole wave.

## ABI transitions in clean roots

Run only the native clean-install scenario with the same prerequisites as the full
suite. Use a new output directory.

```sh
RPM_WAVE_TEST_OUTPUT=$(mktemp -d)
export RPM_WAVE_TEST_OUTPUT
RUN_RPM_INTEGRATION=1 python3 -m unittest discover -s tests \
  -p test_build_waves_integration.py -k clean_abi_transition -v
```

The test builds a baseline (G0) with two shared libraries, a client and an
unrelated RPM. Each subsequent transaction changes one file in A. The planner
compares recipe hashes against G0 and selects the work. The table gives the
expected results in wave order.

| Change in A | Rebuilds | Installed client |
| --- | --- | --- |
| Change the SONAME from 1 to 2 | A, B, client | Loads B.so.2 and prints 2 |
| Change the header in the development RPM | A, B | Keeps its original binary and prints 2 |
| Add an export | A | Keeps its original binary and prints 1 |

B follows the major version of A at link time. Only B installs the development
RPM to compile its source. The client requires diffutils for its acceptance
test. The runtime root must exclude diffutils, development packages and build tools.

G0 supplies the planner baseline. For each change, DNF5 installs the
candidate in an empty root inside a fresh container. The pinned builder
runs offline and uses only the local repositories. The fixture RPMs are
unsigned. The test checks dependencies and sealed RPM digests, loads all
symbols at startup, runs the client and records the installed inventory. It compares the installed package
identities and file digests with the candidate RPMs. The SONAME change
must remove the obsolete libraries from the runtime root.

### Evidence and automation baseline

Each native run writes `abi/abi-report.json`. It records the expected and
observed waves, input archive bytes, build counts, elapsed seconds and
final RPM checksums. Archive bytes measure the input payload for binary
workers. They exclude tool downloads and network protocol overhead. The
commands log includes the DNF transaction for each candidate. The workflow retains the input
locks, source manifests, build state and acceptance evidence.

Replay the fault cases without a builder or network connection.

```sh
python3 -m unittest discover -s tests -p test_abi_replay.py -v
```

The workflow checks both reports against the tested Git revision. To repeat
that check, extract the two small report artifacts into
`reports/abi-x86_64` and `reports/abi-aarch64` and run `python3 tests/abi_replay.py reports REVISION`.

The offline traces model lost workers, duplicates, a changed base, manual
intervention and an incompatible consumer. They test which results may pass
the fixture gate. They do not retry live jobs or change production releases.
The native runs stop before queue admission. Worker wait time, PR time, queue time and
publication lag remain null until the coordinator supplies timestamps.
Repeat these cases with real events in staging before the cutover in #145.
