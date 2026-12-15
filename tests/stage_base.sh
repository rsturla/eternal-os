#!/usr/bin/env bash
# Exercise the signed install without any release credentials or public writes.
set -euo pipefail
arch=$(uname -m)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
repo=$work/rpms
mkdir "$repo"
image=$(python3 -c 'import yaml; print(yaml.safe_load(open("profiles/eternal.profile.yaml"))["builder"]["image"])')
podman run --rm -v "$repo:/rpms:Z" "$image" dnf5 -y --installroot=/empty \
  --releasever=rolling --setopt=install_weak_deps=False --repo=eternal \
  --repofrompath="eternal,https://packages.eternal.sturla.tech/rolling/$arch" \
  download --resolve --alldeps --destdir=/rpms eternal-base

# Exercise co-installation with util-linux before the ownership fix reaches rolling.
rpmx build packages/shadow-utils/package.yaml --output "$work/build" --arch "$arch" --build-release 1
for file in "$repo"/shadow-utils-*.rpm; do
  if [[ $(rpm -qp --qf '%{NAME}' "$file") == shadow-utils ]]; then
    rm "$file"
  fi
done
for file in "$work/build/$arch"/*.rpm; do
  if [[ $(rpm -qp --qf '%{NAME}' "$file") == shadow-utils ]]; then
    cp "$file" "$repo/"
  fi
done

rpmx keygen --bits 2048 --output "$work/test.asc"
rpmx sign --signing-key "$work/test.asc" "$repo"/*.rpm
createrepo_c --quiet "$repo"
index=$repo/repodata/repomd.xml
export GNUPGHOME=$work/keys
mkdir -m 700 "$GNUPGHOME"
gpg --batch --import "$work/test.asc"
gpg --batch --armor --detach-sign "$index"
scripts/eternal-build candidate check-base --repository "$repo" \
  --index-sha256 "$(sha256sum "$index" | cut -d' ' -f1)" \
  --public-key "$work/test.asc.pub" --output "$1"
