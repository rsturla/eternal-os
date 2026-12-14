#!/usr/bin/env python3
import sys
from eternal_build.cli import main

if __name__ == '__main__':
    main(['worker', *sys.argv[1:]])
