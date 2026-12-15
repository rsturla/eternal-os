#!/bin/sh
set -eu
state=$(mktemp -d "$PWD/dnf.XXXXXXXX")
trap 'rm -rf "$state"' 0
mkdir "$state/repos"
dnf5 --setopt=reposdir="$state/repos" --setopt=plugins=False \
  --setopt=persistdir="$state/persist" --setopt=cachedir="$state/cache" \
  --setopt=logdir="$state/log" "$@"
