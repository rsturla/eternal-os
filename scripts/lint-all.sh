#!/usr/bin/env bash
# Validate every recipe in the repository, including bootstrap variants.
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
rpmx=${RPMX:-rpmx}

args=()
while (($# > 0)); do
  case "$1" in
    --strict) args+=(--strict) ;;
    -h | --help)
      echo "usage: $0 [--strict]"
      exit 0
      ;;
    *)
      echo "unknown argument: $1" >&2
      exit 2
      ;;
  esac
  shift
done

python3 -m unittest discover -s "$root/tests" -p 'test_*.py'
python3 "$root/scripts/check-package-names.py"

exec python3 "$root/scripts/lint-recipes.py" "$rpmx" "${args[@]}"
