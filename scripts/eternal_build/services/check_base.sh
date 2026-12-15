#!/bin/bash
# Runs inside a disposable, network-isolated native container. Reserve stdout
# for the solver transaction and final inventory.
set -euo pipefail
export LC_ALL=C
printf '%s  /candidate/repodata/repomd.xml\n' "$1" | sha256sum -c - >&2
mkdir /clean
rpmkeys --root /clean --import /key
# Some RPM versions expose imported keys as pseudo-packages. Subtract only
# the inventory observed before the transaction.
inventory() {
    rpm --root /clean -qa --qf '%{NAME}-%|EPOCH?{%{EPOCH}:}:{}|%{VERSION}-%{RELEASE}.%{ARCH}\n' | sort
}
inventory > /initial
dnf=(dnf5 -y --installroot=/clean --releasever=rolling --setopt=install_weak_deps=False
     --setopt=pkg_gpgcheck=True --setopt=localpkg_gpgcheck=True)
"${dnf[@]}" --repofrompath=eternal,file:///candidate --repo=eternal \
    --setopt=eternal.gpgkey=file:///key install --store=/txn eternal-base >&2
rpmkeys --root /clean --define '_pkgverify_level signature' --checksig /txn/packages/*.rpm >&2
"${dnf[@]}" replay /txn >&2
"${dnf[@]}" check >&2
# The remaining arguments are the resolved installed test from rpmx plan.
shift
chroot /clean "$@" </dev/null >&2
cat /txn/transaction.json
printf '\n---inventory---\n'
inventory | comm -13 /initial -
