#!/usr/bin/env python3
"""Report private staging storage usage. This command never deletes objects."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import time

from eternal_build.adapters.objects import Local
from eternal_build.services.retention import audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--local', required=True, type=Path)
    parser.add_argument('--snapshot', required=True, type=Path)
    parser.add_argument('--grace-seconds', type=int, required=True)
    args = parser.parse_args()
    result = audit(Local(args.local), args.snapshot, now=int(time.time()), grace=args.grace_seconds)
    print(json.dumps(asdict(result), sort_keys=True))


if __name__ == '__main__':
    main()
