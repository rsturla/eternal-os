#!/usr/bin/env bash
# Keep the subscription client and its credentials outside the build root.
set -euo pipefail
set +x
org=${RHEL_ORG_ID:?missing RHEL_ORG_ID}
key=${RHEL_ACTIVATION_KEY:?missing RHEL_ACTIVATION_KEY}
unset RHEL_ORG_ID RHEL_ACTIVATION_KEY
cd "$(dirname "$0")/.."
arch=$(uname -m)
lock=$PWD/bootstrap/seeds/client-$arch.sha256
seed=$PWD/bootstrap/.work/rhel/$arch
test -s "$lock"
if [[ -e $seed ]]; then
    echo "Seed exists at $seed. Use a clean checkout for a new capture." >&2
    exit 1
fi
mkdir -p "$(dirname "$seed")"
work=$(mktemp -d)
trap 'podman unshare rm -rf "$work"' EXIT
PYTHONPATH=scripts python3 - "$arch" >"$work/packages" <<'PYTHON'
import sys

from eternal_build.services.ladder import bootstrap_plan, seed_packages

print(*seed_packages(bootstrap_plan(sys.argv[1])), sep='\n')
PYTHON
mapfile -t packages <"$work/packages"
mkdir "$work/client" "$work/downloads"
cd "$work/downloads"
export base="https://cdn-ubi.redhat.com/content/public/ubi/dist/ubi10/10/$arch"
# Role comments apply to the next pinned RPM. sha256sum ignores comments.
layout=$(awk '/^# layout$/ {getline; print $2}' "$lock")
release=$(awk '/^# release / {getline; print $2}' "$lock")
signing_key=$(awk '/^# release / {print $3}' "$lock")
[[ "$signing_key" =~ ^/etc/pki/rpm-gpg/[A-Za-z0-9._-]+$ ]]
awk '!/^#/ {print $2}' "$lock" | xargs -P 8 -n 1 bash -ec '
    curl --retry 4 --proto "=https" --fail --silent --show-error --location \
        --create-dirs --output "$1" "$base/$1"
' fetch
sha256sum --quiet -c "$lock"
# Install the filesystem links first. Do not run package scripts on the host.
podman unshare bash -ec '
    set -o pipefail
    cd ../client
    for rpm in "../downloads/$1" ../downloads/*/os/Packages/*/*.rpm; do
        rpm2cpio "$rpm" | cpio -idmu --quiet
    done
' extract "$layout"
cp "$release" "$work/client/tmp/release.rpm"
printf '%s\n%s\n' "$org" "$key" | podman unshare bwrap \
    --bind "$work/client" / --unshare-pid --dev /dev --proc /proc \
    --ro-bind /sys/devices/system/cpu /sys/devices/system/cpu \
    --ro-bind /etc/resolv.conf /etc/resolv.conf --clearenv \
    --setenv PATH /usr/bin:/usr/sbin --setenv HOME /root --chdir / bash -ec '
    set -o pipefail
    update-ca-trust
    rpm --import "$1"
    shift
    rpm -i --justdb --nodeps /tmp/release.rpm
    read -r org
    read -r key
    cleanup() {
        if test -s /etc/pki/consumer/cert.pem; then
            subscription-manager unregister >/dev/null || exit 1
        fi
    }
    trap cleanup EXIT
    subscription-manager register --name="eternal-$(cat /proc/sys/kernel/random/uuid)" \
        --org="$org" --activationkey="$key" >/tmp/register.log 2>&1 || {
        echo "Red Hat registration failed" >&2
        exit 1
    }
    unset org key
    # An activation key can set a release for another RHEL major version.
    subscription-manager release --unset
    arch=$(uname -m)
    mkdir /tmp/seed
    dnf-3 --releasever=10 --disablerepo="*" \
        --enablerepo="rhel-10-for-$arch-baseos-rpms" \
        --enablerepo="rhel-10-for-$arch-appstream-rpms" \
        --enablerepo="codeready-builder-for-rhel-10-$arch-rpms" \
        --setopt=install_weak_deps=False download --resolve --alldeps --destdir=/tmp/seed \
        "$@"
    cd /tmp/seed
    rpmkeys --define "_pkgverify_level signature" --checksig ./*.rpm
    sha512sum ./*.rpm > SHA512SUMS
' capture "$signing_key" "${packages[@]}"
mv "$work/client/tmp/seed" "$seed"
