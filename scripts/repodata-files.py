#!/usr/bin/env python3
"""List or verify the current snapshot's local metadata files."""

import argparse
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

from eternal_build.adapters.repodata import metadata_files, verify


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--verify', action='store_true')
    parser.add_argument('--additional', action='store_true', help='list policy metadata with its type')
    parser.add_argument('index', type=Path)
    args = parser.parse_args()
    if args.verify:
        verify(args.index)
        return
    for kind, href, _, _ in metadata_files(args.index):
        if args.additional:
            if kind in {'group', 'group_gz', 'updateinfo'}:
                print(f'{kind}\t{href}')
        else:
            print(href)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, ET.ParseError) as error:
        sys.exit(str(error))
