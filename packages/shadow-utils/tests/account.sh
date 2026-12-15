#!/bin/sh
set -eu
# Minimal test roots may have no entry for the namespace's root caller.
if ! getent passwd 0; then
  printf 'root:!:0:0:root:/root:/bin/sh\n' >> /etc/passwd
fi
for database in /etc/shadow /etc/gshadow; do
  if test ! -e "$database"; then install -m 0600 /dev/null "$database"; fi
done
groupadd --gid 24567 rpmx-probe-group
useradd --uid 24567 --gid rpmx-probe-group --no-create-home --shell /bin/sh rpmx-probe
