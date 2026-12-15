#!/usr/bin/env python3
"""Stage sealed acceptance inputs or restore a native batch from a trusted index."""

import argparse
from dataclasses import asdict
import json
import sys
from pathlib import Path

from eternal_build.adapters import objects
from eternal_build.adapters.signed_reads import SignedReads
from eternal_build.services import acceptance_inputs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--arch', choices=['x86_64', 'aarch64'], required=True)
    location = parser.add_mutually_exclusive_group(required=True)
    location.add_argument('--local', type=Path)
    location.add_argument('--r2', nargs=2, metavar=('ACCOUNT_ID', 'STAGING_BUCKET'))
    location.add_argument('--signed-reads', nargs=2, metavar=('ACCOUNT_ID', 'STAGING_BUCKET'),
                          help='restore using a JSON map of temporary GET URLs on stdin')
    modes = parser.add_subparsers(dest='mode', required=True)
    stage = modes.add_parser('stage')
    stage.add_argument('--state', type=Path, required=True)
    stage.add_argument('--artifacts', type=Path, required=True)
    stage.add_argument('--repository', type=Path, required=True)
    restore = modes.add_parser('restore')
    restore.add_argument('--sha256', required=True)
    restore.add_argument('--size', type=int, required=True)
    restore.add_argument('--output', type=Path, required=True)
    restore.add_argument('packages', nargs='+')
    args = parser.parse_args()
    store: objects.Readable
    if args.signed_reads:
        if args.mode != 'restore':
            parser.error('signed reads only support restore')
        store = SignedReads(*args.signed_reads, json.load(sys.stdin))
    else:
        store = objects.Local(args.local) if args.local else objects.R2(*args.r2)
    if args.mode == 'stage':
        root = acceptance_inputs.stage(store, args.state, args.artifacts, args.repository, args.arch)
        print(json.dumps(asdict(root)))
    else:
        root = objects.Object(args.sha256, args.size)
        size = acceptance_inputs.materialize(store, root, args.arch, args.packages, args.output)
        print(json.dumps({'bytes': size, 'arch': args.arch, 'packages': args.packages}))


if __name__ == '__main__':
    main()
