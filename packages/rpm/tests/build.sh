#!/usr/bin/env bash
set -euo pipefail
mkdir -p rpmbuild/{BUILD,BUILDROOT,RPMS,SOURCES,SPECS,SRPMS}
for version in "$@"; do
  rpmbuild -bb "$TEST_FILES/probe.spec" --define "_topdir $PWD/rpmbuild" \
    --define "probe_version $version" --define '__os_install_post %{nil}'
done
