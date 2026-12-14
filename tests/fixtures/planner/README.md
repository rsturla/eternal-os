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
