"""One file policy for PR selection, working-tree hashes and candidate reuse."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[3]
CANARY = 'eternal-release'
# Keep this explicit. A new helper under scripts/ is a production input until
# reviewed. In particular, repository assembly and RPM fingerprinting count.
PLANNING = {
    'scripts/eternal-build', 'scripts/eternal_build/cli.py',
    'scripts/bootstrap-waves.py', 'scripts/rebootstrap.py', 'scripts/rhel-seed.sh',
    'scripts/affected.sh', 'scripts/build-transaction.py', 'scripts/actions-build.py',
    'scripts/build-waves.py', 'scripts/transaction-artifacts.py',
    'scripts/publish-repo.sh', 'scripts/publish-bucket.sh',
    'scripts/eternal_build/planner/report.py', 'scripts/eternal_build/planner/graph.py',
    'scripts/eternal_build/domain/model.py', 'scripts/eternal_build/planner/readiness.py',
    'scripts/eternal_build/services/transaction.py', 'scripts/eternal_build/services/publication.py',
    'scripts/eternal_build/services/execution.py', 'scripts/eternal_build/services/bootstrap.py',
    'scripts/eternal_build/adapters/local.py', 'scripts/eternal_build/adapters/storage.py',
    'scripts/eternal_build/domain/state.py', 'scripts/eternal_build/adapters/events.py',
    'scripts/eternal_build/services/ladder.py', 'scripts/eternal_build/adapters/github.py',
}


def owner(path: str) -> str | None:
    """Return the affected recipe, '*' for all recipes, or None for no RPM."""
    if path in PLANNING:
        return None
    if path in ('.rpmx-revision', 'rpmx-defaults.yaml') or path.startswith(
            ('scripts/', 'profiles/', 'packages/openssf-compiler-options/')):
        return '*'
    parts = path.split('/', 2)
    if len(parts) == 3 and parts[0] == 'packages':
        return parts[1]
    return None


def git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(['git', '-C', root, *args])


def entries(data: bytes):
    return (os.fsdecode(item) for item in data.split(b'\0') if item)


def tree_inputs(root: Path, tree: str, package: str) -> dict[str, str]:
    """Git metadata includes both the executable bit and immutable blob ID."""
    result = {}
    for entry in entries(git(root, 'ls-tree', '-rz', tree)):
        metadata, path = entry.split('\t', 1)
        if owner(path) in ('*', package):
            result[path] = metadata
    return result


def selected(names: list[str], base: str | None) -> list[str]:
    for ref in ([base] if base else ['origin/HEAD', 'origin/main', 'main']):
        merge = subprocess.run(['git', '-C', ROOT, 'merge-base', ref, 'HEAD'], capture_output=True)
        if not merge.returncode:
            break
    else:
        print('No merge base found, selecting every package', file=sys.stderr)
        return names
    # Include both ends of renames, including moves between package directories.
    paths = set(entries(git(ROOT, 'diff', '--no-renames', '--name-only', '-z', merge.stdout.strip().decode(), 'HEAD')))
    paths.update(entries(git(ROOT, 'diff', '--no-renames', '--name-only', '-z', 'HEAD')))
    paths.update(entries(git(ROOT, 'ls-files', '-z', '--others', '--exclude-standard')))
    # Only PR selection uses a canary. Builder changes invalidate all cache keys.
    affected = {owner(path) for path in paths if path != '.rpmx-revision'}
    if '*' in affected:
        return names
    changed = sorted(set(names).intersection(affected))
    if not changed and '.rpmx-revision' in paths:
        if CANARY not in names:
            raise SystemExit(f'canary package {CANARY!r} does not exist')
        return [CANARY]
    return changed


def hashes(names: list[str]):
    """Read each shared file once. Frame fields so file boundaries are unambiguous."""
    shared = hashlib.sha256()
    local = {name: hashlib.sha256() for name in names}
    paths = git(ROOT, 'ls-files', '-z', '--cached', '--others', '--exclude-standard')
    for path in sorted(set(entries(paths)), key=os.fsencode):
        scope = owner(path)
        if scope is None or (scope != '*' and scope not in local):
            continue
        file = ROOT / path
        try:
            mode = file.lstat().st_mode
        except FileNotFoundError:
            continue  # Deleted in the working tree.
        if file.is_symlink():
            payload = hashlib.sha256(os.fsencode(os.readlink(file))).digest()
        else:
            with file.open('rb') as source:
                payload = hashlib.file_digest(source, 'sha256').digest()
        target = shared if scope == '*' else local[scope]
        target.update(os.fsencode(path) + b'\0' + str(mode & 0o170100).encode() + b'\0' + payload)
    for name in names:
        yield name, hashlib.sha256(shared.digest() + local[name].digest()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    affected = commands.add_parser('affected')
    affected.add_argument('--base')
    affected.add_argument('--all', action='store_true')
    affected.add_argument('--json', action='store_true')
    commands.add_parser('hash').add_argument('names', nargs='*')
    args = parser.parse_args()
    names = sorted(p.parent.name for p in (ROOT / 'packages').glob('*/package.yaml') if p.is_file())
    if args.command == 'affected':
        result = names if args.all else selected(names, args.base)
        if args.json:
            print(json.dumps(result, separators=(',', ':')))
        else:
            for name in result:
                print(name)
    else:
        for name in args.names:
            if name not in names:
                raise SystemExit(f'unknown package: {name}')
        for name, digest in hashes(args.names or names):
            print(name, digest)


if __name__ == '__main__':
    main()
