#!/usr/bin/env bash
set -euo pipefail

# Match the revision and binary record produced by .github/actions/setup-rpmx.
root=${RPMX_ROOT:-"$HOME/.local/share/rpmx"}
if [[ -z ${RPMX_ROOT:-} && -d ../../.work/rehearsal-rpmx ]]; then
  root="$(cd ../../.work/rehearsal-rpmx && pwd)"
fi
export RPMX="$root/bin/rpmx"
if [[ "$root" != /* || ! -x "$RPMX" || ! -f "$root/binary.sha256" ]] ||
   ! (cd ../.. && sha256sum .rpmx-revision "$RPMX" | cmp -s - "$root/binary.sha256"); then
  echo "Missing or stale pinned rpmx in $root. See 'Rehearse one RPM change' in services/pipeline/README.md." >&2
  exit 1
fi
# The second line is the binary digest checked above.
RPMX_SHA256="$(awk 'NR==2 {print $1}' "$root/binary.sha256")"
export RPMX_SHA256
if [[ ${1:-} == restore-preview || ${1:-} == verify-preview ]]; then
  exec node test/restore-preview.ts "$1"
fi
if [[ ${1:-} == check-admission ]]; then
  exec node test/check-admission.ts
fi
if [[ ${1:-} == stage-preview ]]; then
  # The lease covers replication only. Verification starts after acknowledgement.
  : "${PREVIEW_R2_PRIMARY:?missing preview buckets}" "${PREVIEW_PUBLIC_KEY_FILE:?missing receipt public key}"
  export SANDBOX_MODE=release
  node test/sandbox.ts stage-preview
  unset CLOUDFLARE_API_TOKEN PREVIEW_QUEUE_ID PREVIEW_SIGNING_KEY_FILE
  scratch=$(mktemp -d)
  trap 'rm -rf -- "$scratch"' EXIT
  PREVIEW_STORE="$scratch" node test/restore-preview.ts stage-preview
  exit
fi
if [[ ${1:-} == sandbox ]]; then
  exec node test/sandbox.ts
fi
exec node --test test/rehearsal.ts
