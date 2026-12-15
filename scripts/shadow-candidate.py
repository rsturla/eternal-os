#!/usr/bin/env python3
"""Compare a private object-store round trip with an accepted candidate."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import tempfile

from eternal_build.adapters import objects
from eternal_build.services import shadow
from eternal_build.evidence.records import audit, fingerprint


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('candidate', type=Path)
    parser.add_argument('--tree', required=True)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--artifacts', type=Path, help='also check the original source locks and RPM receipts')
    location = parser.add_mutually_exclusive_group(required=True)
    location.add_argument('--local', type=Path)
    location.add_argument('--r2', nargs=2, metavar=('ACCOUNT_ID', 'STAGING_BUCKET'))
    args = parser.parse_args()
    report = audit(args.candidate, args.artifacts, args.tree, args.commit) if args.artifacts else None
    store: objects.Store = objects.Local(args.local) if args.local else objects.R2(*args.r2)
    root = shadow.mirror(store, args.candidate, args.tree, args.commit)
    if shadow.mirror(store, args.candidate, args.tree, args.commit) != root:
        raise ValueError('replay changed the manifest')
    with tempfile.TemporaryDirectory() as directory:
        candidate = Path(directory) / 'restored'
        shadow.restore(store, root, candidate, args.tree, args.commit)
        if (candidate / 'candidate.json').read_bytes() != (args.candidate / 'candidate.json').read_bytes():
            raise ValueError('restored inventory differs')
        files = shadow.inventory(store, root)
        if report and audit(candidate, args.artifacts, args.tree, args.commit) != report:
            raise ValueError('restored build evidence differs')
        print(json.dumps({'audit': fingerprint(report) if report else None, 'manifest': asdict(root), 'files': len(files),
                          'bytes': sum(ref.size for ref in files.values())}))


if __name__ == '__main__':
    main()
