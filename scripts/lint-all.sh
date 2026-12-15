#!/usr/bin/env bash
# Default to the complete suite, including bootstrap variants.
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
rpmx=${RPMX:-rpmx}

args=()
base=
while (($# > 0)); do
  case "$1" in
    --base)
      base=${2:?missing base}
      shift
      ;;
    --strict) args+=(--strict) ;;
    -h | --help)
      echo "usage: $0 [--base REF] [--strict]"
      exit 0
      ;;
    *)
      echo "unknown argument: $1" >&2
      exit 2
      ;;
  esac
  shift
done

# Fixture commands must not write into the live job summary.
unset GITHUB_STEP_SUMMARY
cd "$root"
scope=full
if [[ -n $base ]]; then
  scope=$(python3 scripts/eternal_build/planner/inputs.py lint-scope --base "$base")
fi
echo "Lint scope: $scope"
case "$scope" in
  docs) exit 0 ;;
  recipes)
    python3 -m unittest tests.test_recipe_policy tests.test_production_profiles
    args+=(--base "$base")
    ;;
  full) python3 -m unittest discover -s "$root/tests" -p 'test_*.py' ;;
  *) exit 1 ;;
esac
python3 "$root/scripts/check-package-names.py"

exec python3 "$root/scripts/lint-recipes.py" "$rpmx" "${args[@]}"
