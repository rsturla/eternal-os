"""Mirror an accepted candidate for comparison. Never sign or publish from here."""

from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import tempfile

from eternal_build.adapters import objects
from eternal_build.adapters.storage import read_json, unique_fields
from eternal_build.services.artifacts import digest
from eternal_build.services.publication import verify_candidate


def mirror(store: objects.Store, candidate: Path, tree: str, commit: str) -> objects.Object:
    # Pin the index before verification so a changed inventory cannot be substituted.
    index = candidate / 'candidate.json'
    raw = index.read_bytes()
    expected = sha256(raw).hexdigest()
    files = json.loads(raw, object_pairs_hook=unique_fields)['files']
    verify_candidate(candidate, tree, commit)
    if digest(index) != expected:
        raise ValueError('candidate changed while verifying')
    entries = {name: asdict(objects.put(store, candidate / name, value))
               for name, value in sorted(files.items())}
    entries['candidate.json'] = asdict(objects.put(store, index, expected))
    with tempfile.TemporaryDirectory() as directory:
        manifest = Path(directory) / 'manifest.json'
        manifest.write_text(json.dumps({'schema': 'shadow/v1', 'files': entries},
                                       separators=(',', ':'), sort_keys=True))
        return objects.put(store, manifest, digest(manifest))


def inventory(store: objects.Store, root: objects.Object) -> dict[str, objects.Object]:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'manifest.json'
        objects.fetch(store, root, path)
        data = read_json(path)
    if (data.keys() != {'schema', 'files'} or data['schema'] != 'shadow/v1'
            or not isinstance(data['files'], dict) or 'candidate.json' not in data['files']):
        raise ValueError('invalid shadow manifest')
    files = {}
    for name, value in data['files'].items():
        path = Path(name)
        if (not path.parts or path.is_absolute() or '..' in path.parts or str(path) != name
                or not isinstance(value, dict) or value.keys() != {'sha256', 'size'}):
            raise ValueError('unsafe shadow entry')
        files[name] = objects.Object(**value)
    return files


def restore(store: objects.Store, root: objects.Object, destination: Path, tree: str, commit: str) -> None:
    files = inventory(store, root)
    if destination.exists():
        raise FileExistsError(destination)
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        candidate = Path(directory) / 'candidate'
        for name, ref in files.items():
            objects.fetch(store, ref, candidate / name)
        verify_candidate(candidate, tree, commit)
        candidate.rename(destination)


def binaries(store: objects.Store, root: objects.Object, package: str, arch: str,
             destination: Path) -> int:
    """Materialize only one package's target RPMs into a new directory."""
    if arch not in ('x86_64', 'aarch64') or not package or Path(package).name != package or package == '..':
        raise ValueError('invalid package or architecture')
    files = {Path(name).name: ref for name, ref in inventory(store, root).items()
             if Path(name).parent == Path('packages') / package / arch and name.endswith('.rpm')}
    if not files:
        raise ValueError('missing target binaries')
    if destination.exists():
        raise FileExistsError(destination)
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        target = Path(directory) / 'rpms'
        for name, ref in files.items():
            objects.fetch(store, ref, target / name)
        target.rename(destination)
    return sum(ref.size for ref in files.values())
