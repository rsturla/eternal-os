#!/usr/bin/env bash
set -euo pipefail
exec python3 "$(dirname "${BASH_SOURCE[0]}")/eternal_build/planner/inputs.py" affected "$@"
