#!/usr/bin/env bash
set -euo pipefail

mkdir locale
# A private name ensures an installed en_US locale cannot satisfy the probe.
localedef --no-archive -i en_US -f UTF-8 "$PWD/locale/eternal_TEST.utf8"

# Ubuntu can restrict /usr/bin/locale from reading the test workspace.
gcc -Wall -Werror -x c -o read-locale - <<'C'
#include <langinfo.h>
#include <locale.h>
#include <stdio.h>
#include <string.h>

int main(void) {
  if (!setlocale(LC_ALL, "eternal_TEST.utf8")) {
    perror("setlocale");
    return 1;
  }
  puts(nl_langinfo(CODESET));
  return strcmp(nl_langinfo(CODESET), "UTF-8") != 0;
}
C
LOCPATH="$PWD/locale" ./read-locale
