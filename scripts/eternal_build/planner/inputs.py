"""One file policy for PR selection, working-tree hashes and candidate reuse."""

import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[3]
# A new transaction can use new defaults without rebuilding published RPMs.
# Keep worker inputs and the formats of stored RPM evidence compatible.
# Selection is checked against the catalog. Publication runs on the merged tree.
CHECKPOINT_INPUTS = (
    '.rpmx-revision', 'rpmx-defaults.yaml', 'profiles', 'rebuild-policy.yaml',
    'rebuild-requirements.yaml', 'scripts/package-hash.sh',
    'scripts/eternal_build/planner/checkpoint.py', 'scripts/eternal_build/planner/impact.py',
    'scripts/eternal_build/worker_cli.py', 'scripts/eternal_build/services/artifacts.py',
    'scripts/eternal_build/adapters/rpmx.py', 'scripts/eternal_build/adapters/repository.py',
    'scripts/eternal_build/adapters/filtering.py', 'scripts/eternal_build/evidence/elf.py',
    'scripts/eternal_build/evidence/fingerprints.py', 'scripts/eternal_build/evidence/provenance.py',
    'scripts/eternal_build/evidence/recovery.py', 'scripts/eternal_build/evidence/seed.py', 'scripts/accept-rpms.py',
)


def owner(path: str) -> str | None:
    """Only the package directory defines a recipe. Keep nested context READMEs."""
    parts = path.split('/', 2)
    if len(parts) == 3 and parts[0] == 'packages' and parts[2] != 'README.md':
        return parts[1]
    return None


def git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(['git', '-C', root, *args])


def entries(data: bytes):
    return (os.fsdecode(item) for item in data.split(b'\0') if item)


def tree_inputs(root: Path, tree: str, package: str) -> dict[str, str]:
    """Git metadata includes both the executable bit and immutable blob ID."""
    result = {}
    for entry in entries(git(root, 'ls-tree', '-rz', tree, '--', f'packages/{package}')):
        metadata, path = entry.split('\t', 1)
        if owner(path) == package:
            result[path] = metadata
    return result


def tests_only(root: Path, old: str, new: str, name: str) -> bool:
    """Compare only installed-output tests. Build checks stay build inputs."""
    import yaml

    path = f'packages/{name}/package.yaml'
    before, after = (tree_inputs(root, tree, name) for tree in (old, new))
    if path not in before or path not in after or before[path].split()[0] != after[path].split()[0]:
        return False
    if before.pop(path) == after.pop(path) or before != after:
        return False

    def without_tests(tree):
        recipe = yaml.safe_load(git(root, 'show', f'{tree}:{path}'))
        for output in recipe.get('outputs', []):
            output.pop('tests', None)
        return json.dumps(recipe, sort_keys=True)

    return without_tests(old) == without_tests(new)


def changed_paths(base: str | None) -> set[str] | None:
    for ref in ([base] if base else ['origin/HEAD', 'origin/main', 'main']):
        merge = subprocess.run(['git', '-C', ROOT, 'merge-base', ref, 'HEAD'], capture_output=True)
        if not merge.returncode:
            break
    else:
        return None
    # Include both ends of renames, including moves between package directories.
    paths = set(entries(git(ROOT, 'diff', '--no-renames', '--name-only', '-z', merge.stdout.strip().decode(), 'HEAD')))
    paths.update(entries(git(ROOT, 'diff', '--no-renames', '--name-only', '-z', 'HEAD')))
    paths.update(entries(git(ROOT, 'ls-files', '-z', '--others', '--exclude-standard')))
    return paths


def lint_scope(paths: set[str] | None) -> str:
    """Only narrow validation for changes with known, isolated inputs."""
    if not paths:
        return 'full'
    scope = 'docs'
    for path in paths:
        if (path == 'README.md' or (path.startswith('docs/') and path.endswith('.md'))
                or (path.startswith('packages/') and path.endswith('/README.md') and path.count('/') == 2)):
            continue
        package = owner(path)
        if not package or not (ROOT / 'packages' / package / 'package.yaml').is_file():
            return 'full'
        scope = 'recipes'
    return scope


def selected(names: list[str], base: str | None) -> list[str]:
    paths = changed_paths(base)
    if paths is None:
        print('No merge base found, selecting every package', file=sys.stderr)
        return names
    return select_paths(names, paths, lambda: (ROOT / '.rpmx-canary').read_text().strip())


def select_paths(names: list[str], paths: set[str], read_canary) -> list[str]:
    affected = {owner(path) for path in paths}
    # The publisher carries retained RPMs forward. A missing recipe cannot
    # withdraw those RPMs, even when a replacement directory was added.
    removed = sorted(name for name in affected if name and name not in names
                     and f'packages/{name}/package.yaml' in paths)
    if removed:
        raise SystemExit('cannot retire published RPMs by deleting or renaming recipes: ' + ', '.join(removed))
    changed = sorted(set(names).intersection(affected))
    if not changed and '.rpmx-revision' in paths:
        canary = read_canary()
        if canary not in names:
            raise SystemExit(f'canary package {canary!r} does not exist')
        return [canary]
    return changed


def committed_selection(root: Path, base: str, head: str) -> list[str]:
    """Read a single frozen change without checkout, filters or working-tree inputs."""
    if not all(re.fullmatch('[0-9a-f]{40}', oid) for oid in (base, head)):
        raise ValueError('expected full commit IDs')
    if git(root, 'rev-list', '--parents', '-1', head).decode().split() != [head, base]:
        raise ValueError('expected the exact base as sole parent')
    paths = set(entries(git(root, 'diff-tree', '-r', '--no-commit-id', '--no-renames',
                            '--no-ext-diff', '--no-textconv', '--name-only', '-z', base, head)))
    names = []
    for entry in entries(git(root, 'ls-tree', '-rz', head, '--', 'packages')):
        metadata, path = entry.split('\t', 1)
        if re.fullmatch('packages/[^/]+/package[.]yaml', path):
            if not metadata.startswith(('100644 blob ', '100755 blob ')):
                raise ValueError('expected regular recipe files')
            names.append(path.split('/')[1])

    def canary():
        if int(git(root, 'cat-file', '-s', head + ':.rpmx-canary')) > 256:
            raise ValueError('invalid canary')
        return git(root, 'cat-file', 'blob', head + ':.rpmx-canary').decode().strip()

    return select_paths(names, paths, canary)


def hashes(names: list[str]):
    """Frame package-local paths, file types, executable bits and contents."""
    local = {name: hashlib.sha256() for name in names}
    paths = git(ROOT, 'ls-files', '-z', '--cached', '--others', '--exclude-standard', '--', 'packages')
    for path in sorted(set(entries(paths)), key=os.fsencode):
        scope = owner(path)
        if scope is None or scope not in local:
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
        local[scope].update(os.fsencode(path) + b'\0' + str(mode & 0o170100).encode() + b'\0' + payload)
    for name in names:
        yield name, local[name].hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    affected = commands.add_parser('affected')
    affected.add_argument('--base')
    affected.add_argument('--commit', help='compare a direct child of --base in the current repository')
    affected.add_argument('--all', action='store_true')
    affected.add_argument('--json', action='store_true')
    commands.add_parser('lint-scope').add_argument('--base', required=True)
    commands.add_parser('hash').add_argument('names', nargs='*')
    args = parser.parse_args()
    if args.command == 'affected' and args.commit is not None:
        if not args.base or args.all:
            parser.error('--commit requires --base and excludes --all')
        result = committed_selection(Path.cwd(), args.base, args.commit)
        if args.json:
            print(json.dumps(result, separators=(',', ':')))
        else:
            for name in result:
                print(name)
        return
    names = sorted(p.parent.name for p in (ROOT / 'packages').glob('*/package.yaml') if p.is_file())
    if args.command == 'lint-scope':
        print(lint_scope(changed_paths(args.base)))
    elif args.command == 'affected':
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


def check_overlap(root: Path, base: str, head: str) -> None:
    """A recipe is the conflict unit, even when Git can merge different files."""
    fork = git(root, 'merge-base', base, head).strip().decode()

    def changed(revision: str) -> set[str]:
        paths = entries(git(root, 'diff', '--no-renames', '--name-only', '-z',
                            fork, revision, '--', 'packages'))
        return {name for path in paths if (name := owner(path))}

    overlap = changed(base) & changed(head)
    if overlap:
        raise ValueError('rebase overlapping recipes: ' + ', '.join(sorted(overlap)))


def check_group(root: Path, base: str, head: str, group: str) -> None:
    """Only one PR may contribute changes to the queue's tested tree."""
    check_overlap(root, base, head)
    git(root, 'merge-base', '--is-ancestor', base, group)
    expected = git(root, 'merge-tree', '--write-tree', base, head).strip()
    if expected != git(root, 'rev-parse', group + '^{tree}').strip():
        raise ValueError('merge group differs from the current base plus one pull request')


if __name__ == '__main__':
    main()
