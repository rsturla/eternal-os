# Planner replay evidence

The tests run offline. The production fixture keeps the common build requirements
and only those provider capabilities used in the ordering graph. Both architectures
had identical recipe targets. The capture script checks this before collapsing
them. Each dispatched target must have a passing resolution report.

| Archive | GitHub Actions artifact | Decision |
| --- | --- | --- |
| 95.zip | [16711108033](https://github.com/rsturla/eternal-os/actions/runs/49196561321/artifacts/16711108033) | 56 ordered first-wave recipes |
| 96.zip | [16732773601](https://github.com/rsturla/eternal-os/actions/runs/49247528381/artifacts/16732773601) | 119 first-wave recipes on both architectures |
| 95-w11.zip | [16718538170](https://github.com/rsturla/eternal-os/actions/runs/49215319091/artifacts/16718538170) | dnf5 invalidated eternal-base |
| 95-final.zip | [16718822646](https://github.com/rsturla/eternal-os/actions/runs/49216578206/artifacts/16718822646) | the rebuilt consumer used the current dnf5 |

To regenerate before the artifacts expire, download the four ZIPs with the names
above. Verify them with `(cd DIRECTORY && sha256sum -c PATH_TO_SHA256SUMS)` using the adjacent checksum file. With PyYAML installed, run `python3 tests/fixtures/planner/capture.py DIRECTORY` from the repository
root. The late repair retains only the dnf5 edge and uses #96's reason wording.
The old snapshot supplies evidence for the ordering rule, not a schema migration.

## Partial clean bootstrap

The x86_64 RHEL experiment ran locally on the t3/rhel-rebootstrap worktree
at f350a9e with an uncommitted eternal-rhel manifest. The recording covers
that experiment only. It does not model or validate the committed Fedora
bootstrap policy. The five stages used 105 distinct seed RPMs and produced
six RPMs in the final Go self-host stage.
No seed RPMs, credentials or published Eternal generation are needed to replay it.

Regenerate with PyYAML and the original local evidence using
`python3 tests/fixtures/planner/capture_bootstrap.py WORK EXPERIMENT`.
WORK is the experiment's bootstrap work directory containing rhel-build,
downstream-plan and smoke. EXPERIMENT contains catalog.json and verified.log.
The experimental bootstrap.yaml must be adjacent to WORK. Add `--check` to
compare the recording with the source manifest, inventory, locks, plans,
catalogue, rejection log and both copies of each scdoc RPM. Capture checks
the rpmx pin from the recorded Git commit, so that commit must be available
locally for regeneration. The original files are private local artifacts. The stale
Make digest comes from the rejection log. The test checks receipt agreement
only. It does not exercise cache refresh.

Each stage records its permitted repositories observed in the locks, new
seed count, named non-seed inputs and verified output checksums. Two separate
downstream runs are preserved. The initial plan admitted 33 recipes and
deferred 81. We retain output names and unsatisfied capabilities, omitting
satisfied requirements. The smaller smoke run limited rpm's prerequisites
to four capabilities. Its next repository contained the scdoc RPM from
the previous wave, leaving cmake, gcc-c++ and python3 unresolved. This was
a stall of the smoke run only. Replay supplies recorded outcomes in place
of external repository assembly and rpmx resolution.

## Fingerprint compatibility

The x86_64 bash-binsh record retains the four fields read by the fingerprint
function. Its shell symlink counts in both modes. The license counts only in
the full policy digest. Both reference hashes were computed with fd75d1b.

## Reproducibility changes in #100

`tools.yaml` projects the verified RPM changes from #99 to the first #100
run onto the input locks of the 119 recipes in #99. The 238 readiness records
agree on the relevant installed binaries across both architectures. The
capture verifies each recorded source-provider list, checks the RPM SHA-256
values against the transaction and compares contracts, shared library exports,
incorporated files and tools. It retains only differences used for invalidation.
There were no ABI or contract differences. The projection tests consumer
selection after the four recipe changes, without simulating wave order or
claiming the original jobs ran with this policy. It also exercises an explicit rebuild policy independently.

To regenerate, download the archives below into one directory before artifact
expiry. Keep the workflow artifact name for each binary ZIP and prefix it
with `99-` or `100-` as indicated. Each binary set needs both architectures.

| Run | Archives |
| --- | --- |
| [#99 wave 23](https://github.com/rsturla/eternal-os/actions/runs/49298598013) | transaction-w24 as 99-w24.zip |
| [#100 wave 14](https://github.com/rsturla/eternal-os/actions/runs/49277401958) | transaction-w15 as 100-w15.zip and 100-binary-w14 for libffi, perl-5.44 and python-3.15 |
| [#99 wave 13](https://github.com/rsturla/eternal-os/actions/runs/49267266626) | 99-binary-w13 for binutils, libffi, perl-5.44 and python-3.15 |
| [#100 wave 13](https://github.com/rsturla/eternal-os/actions/runs/49275325026) | 100-binary-w13 for binutils |

With PyYAML, rpm, rpm2archive and GNU readelf installed, run
`python3 tests/fixtures/planner/capture_tools.py DIRECTORY` from the checkout.
Compare stdout with `tools.yaml`. Recapture after changing file classification.

## Receipt recovery

Use the final `99-w24.zip` above (SHA-256
`232a7e46775518889053513313410461b251433c848ee7f8bc55123f1d8718fb`).
Run a nonempty two-architecture plan against the #99 release, then run

```sh
python3 tests/fixtures/planner/audit_recovery.py .work/transaction/state.json 99-w24.zip
```

The audit checks the published release identity and all 910 RPM inventory
checksums against the candidate. It compares the recovered provider and binary
names with all 238 final readiness locks and rejects external inputs or separate
test roots. This archive is only for independent verification. The planner
needs only the published manifest, repository metadata and RPMs.
