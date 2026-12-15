#!/bin/sh
set -eu
lib="$STAGE/usr/lib64"
mkdir -p "$lib" "$STAGE/usr/bin"
case "$1" in
  abi-a)
    read -r major feature offset < variant
    mkdir -p "$STAGE/usr/include"
    printf 'int fixture_a(void);\n#define OFFSET %s\n' "$offset" > "$STAGE/usr/include/fixture-a.h"
    install -Dm644 LICENSE "$STAGE/usr/share/licenses/abi-a-devel/LICENSE"
    gcc -shared -fPIC -D"$feature" -DMAJOR="$major" -Wl,-soname,libfixture-a.so."$major" \
      a.c -o "$lib/libfixture-a.so.$major"
    ;;
  abi-b)
    # B adopts the SONAME major of the library it links against.
    set -- /usr/lib64/libfixture-a.so.*
    gcc -shared -fPIC -Wl,-soname,libfixture-b.so."${1##*.}" b.c "$1" -o "$lib/libfixture-b.so.${1##*.}"
    ;;
  abi-app)
    gcc app.c /usr/lib64/libfixture-b.so.* -o "$STAGE/usr/bin/abi-app"
    ;;
  abi-unrelated)
    mkdir -p "$STAGE/usr/share/abi-unrelated"
    echo constant > "$STAGE/usr/share/abi-unrelated/data"
    ;;
esac
