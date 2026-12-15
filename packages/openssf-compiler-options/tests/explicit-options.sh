#!/usr/bin/env bash
set -euo pipefail
behavior=$1
cc=$2
shift 2

check_optimization() {
  local expected=$1
  shift
  "$cc" "$@" -dM -E -x c /dev/null > macros
  if [[ $expected == enabled ]]; then
    grep -Fx '#define __OPTIMIZE__ 1' macros
    grep -Fx '#define _FORTIFY_SOURCE 3' macros
  elif grep -q '^#define __OPTIMIZE__ ' macros; then
    exit 1
  fi
}

for policy in "$@"; do
  export GCC_SPEC_FILE=$policy
  case $behavior in
    pie)
      "$cc" "$TEST_FILES/explicit-options.c" -o default
      readelf -h default > header
      grep -E 'Type:[[:space:]]+DYN' header
      test "$(./default)" = explicit-options-ok
      for option in -fno-pie -fno-pic; do
        "$cc" "$option" -dM -E -x c /dev/null > macros
        if grep -E '^#define __(PIE|PIC)__ ' macros; then exit 1; fi
      done
      ;;
    optimization)
      check_optimization disabled -O0
      check_optimization enabled -O2
      check_optimization enabled -O0 -O2
      check_optimization disabled -O2 -O0
      ;;
    *) exit 2 ;;
  esac
done
