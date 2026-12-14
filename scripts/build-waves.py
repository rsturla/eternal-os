#!/usr/bin/env python3
import sys
from eternal_build.cli import main

if __name__ == '__main__':
    if sys.argv[1:2] == ['--empty-baseline']:
        main(['bootstrap', *sys.argv[2:]])
    else:
        main(['execute', *sys.argv[1:]])
