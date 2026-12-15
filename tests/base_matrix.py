"""Attach staging identities or verify both GitHub Actions reports."""

import argparse
import os
from pathlib import Path

from eternal_build.adapters import storage
from eternal_build.evidence import base


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--baseline')
    mode.add_argument('--combine', type=Path)
    args = parser.parse_args()
    commit, run = os.environ['GITHUB_SHA'], os.environ['GITHUB_RUN_ID']
    if args.combine:
        storage.write(args.combine, base.combine(args.directory, commit, run))
        return
    path = args.directory / 'base.json'
    report = storage.read_json(path)
    report['baseline'] = args.baseline
    report['candidate'] = base.staging_id(commit, run, args.baseline)
    storage.write(path, report)


if __name__ == '__main__':
    main()
