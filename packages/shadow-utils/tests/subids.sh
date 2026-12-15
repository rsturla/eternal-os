#!/bin/sh
set -eu
# Seed only the disposable transaction root.
printf 'root:x:0:0:root:/root:/bin/sh\nrpmx-owner:x:24567:24567::/:/bin/false\nrpmx-empty:x:24568:24568::/:/bin/false\n' > /etc/passwd
printf '24567:200000:100\n24567:300000:200\n' > /etc/subuid
printf '24567:500000:50\n' > /etc/subgid
