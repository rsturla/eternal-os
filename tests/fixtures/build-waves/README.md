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
