#!/bin/sh
set -eu
cp "$TEST_FILES/configure.ac" "$TEST_FILES/Makefile.am" "$TEST_FILES/hello.c" .
aclocal
autoconf
automake --add-missing --copy
./configure --prefix="$PWD/dest"
