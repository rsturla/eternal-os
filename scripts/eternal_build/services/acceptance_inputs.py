"""Stage a sealed repository once per architecture and fetch only selected source bundles."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
import shutil
import tempfile

from eternal_build.adapters import objects
from eternal_build.adapters.storage import load_state, read_json, write
from eternal_build.domain.model import Build, Transaction
from eternal_build.services.artifacts import digest, load_bundle


def _layout(name: str, arch: str, wave: int) -> tuple[Path, Path]:
    return (Path(f'source-w{wave}-{name}'),
            Path(f'binary-w{wave}-{name}-{arch}') / name / arch)


def _inputs(source: Path, binary: Path, package: str, arch: str, rpms: dict[str, str]) -> list[str]:
    bundle = load_bundle(source)
    receipt = read_json(binary / 'source-manifest.json')
    if (bundle['package'] != package or arch not in bundle['targets']
            or receipt.get('package') != package or receipt.get('arch') != arch
            or receipt.get('source_manifest') != digest(source / 'manifest.json')
            or receipt.get('binaries') != rpms):
        raise ValueError('acceptance inputs differ from the sealed build')
    return ['manifest.json', 'test-profile.yaml'] + ['src/' + item['file'] for item in bundle['sources']]


def stage(store: objects.Store, state_path: Path, pool: Path, repository: Path, arch: str) -> objects.Object:
    """Publish the index last. The caller must authenticate its digest before use."""
    checkpoint = digest(state_path)
    state = load_state(state_path)
    if not state['builds'] or arch not in state.get('repositories', {}):
        raise ValueError('expected a sealed architecture')
    repo = repository / arch
    index = repo / 'repodata/repomd.xml'
    if digest(index) != state['repositories'][arch]:
        raise ValueError('repository does not match checkpoint')

    staged: dict[str, objects.Object] = {}

    def put(path: Path, expected: str | None = None) -> dict:
        if not path.is_file() or path.is_symlink():
            raise ValueError('invalid staging file')
        checksum = expected or digest(path)
        if checksum not in staged:
            staged[checksum] = objects.put(store, path, checksum)
        return asdict(staged[checksum])

    files = {path.relative_to(repo).as_posix(): put(path)
             for path in sorted(repo.glob('*.rpm')) if not path.name.endswith('.src.rpm')}
    for path in sorted(index.parent.iterdir()):
        files['repodata/' + path.name] = put(path, state['repositories'][arch] if path == index else None)
    subjects = {}
    for name, build in sorted(state['builds'].items()):
        source, binary = _layout(name, arch, build['wave'])
        rpms = {item['file']: item['sha256'] for item in build['targets'][arch]['rpms']}
        if any(files.get(filename, {}).get('sha256') != expected for filename, expected in rpms.items()):
            raise ValueError('missing or changed repository binary')
        names = _inputs(pool / source, pool / binary, name, arch, rpms)
        entries = {key: put(pool / source / key) for key in names}
        entries['source-manifest.json'] = put(pool / binary / 'source-manifest.json')
        subjects[name] = entries
    with tempfile.TemporaryDirectory() as directory:
        manifest = Path(directory) / 'manifest.json'
        write(manifest, {'schema': 'acceptance/v1', 'arch': arch, 'state': put(state_path, checkpoint),
                         'repository': files, 'subjects': subjects})
        return objects.put(store, manifest, digest(manifest))


def _safe_file(name: str, directory: str, suffix: str) -> bool:
    path = Path(name)
    return (path.parent == Path(directory) and str(path) == name and path.name not in ('', '..')
            and '\\' not in name and path.name.endswith(suffix))


@dataclass
class _Reader:
    """Download identical objects once, keeping writable working copies independent."""

    store: objects.Readable
    size: int = 0
    paths: dict[objects.Object, Path] = field(default_factory=dict)

    def fetch(self, entry: dict, path: Path) -> None:
        if not isinstance(entry, dict) or entry.keys() != {'sha256', 'size'}:
            raise ValueError('invalid acceptance object')
        ref = objects.Object(**entry)
        if ref in self.paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.paths[ref], path)
            return
        objects.fetch(self.store, ref, path)
        self.paths[ref] = path
        self.size += ref.size


def _materialize_subject(reader: _Reader, target: Path, package: str, arch: str, build: Build, entries: dict) -> None:
    repo = target / 'repository' / arch
    src, dest = _layout(package, arch, build['wave'])
    source, binary = target / 'pool' / src, target / 'pool' / dest
    if not isinstance(entries, dict):
        raise ValueError('invalid subject')
    for key, entry in entries.items():
        if key == 'source-manifest.json':
            reader.fetch(entry, binary / key)
        elif key in ('manifest.json', 'test-profile.yaml') or _safe_file(key, 'src', '.src.rpm'):
            reader.fetch(entry, source / key)
        else:
            raise ValueError('invalid source path')
    rpms = {item['file']: item['sha256'] for item in build['targets'][arch]['rpms']}
    required = _inputs(source, binary, package, arch, rpms)
    if set(entries) != {'source-manifest.json', *required}:
        raise ValueError('unexpected source files')
    _copy_binaries(repo, binary, rpms)


def _copy_binaries(repo: Path, binary: Path, rpms: dict[str, str]) -> None:
    for filename, expected in rpms.items():
        if (repo / filename).is_symlink() or digest(repo / filename) != expected:
            raise ValueError('changed acceptance binary')
        shutil.copyfile(repo / filename, binary / filename)


def restore_native(directory: Path, state: Transaction, arch: str, packages: list[str],
                   fetch_source: Callable[[int, str, Path], None]) -> None:
    """Restore the same subject layout from architecture-specific Actions artifacts."""
    _validate_request(arch, packages)
    repo = directory / 'repository' / arch
    if (state['pending'] or not set(packages) <= state['builds'].keys()
            or digest(repo / 'repodata/repomd.xml') != state.get('repositories', {}).get(arch)):
        raise ValueError('wrong sealed acceptance snapshot')
    for name in packages:
        build = state['builds'][name]
        src, dest = _layout(name, arch, build['wave'])
        source, binary = directory / 'pool' / src, directory / 'pool' / dest
        fetch_source(build['wave'], src.name, source)
        rpms = {item['file']: item['sha256'] for item in build['targets'][arch]['rpms']}
        _inputs(source, binary, name, arch, rpms)
        _copy_binaries(repo, binary, rpms)


def _validate_request(arch: str, packages: list[str]) -> None:
    if (arch not in ('x86_64', 'aarch64') or not isinstance(packages, list) or not packages
            or not all(isinstance(name, str) for name in packages) or len(packages) != len(set(packages))):
        raise ValueError('invalid acceptance request')


def _validate_index(data: dict, arch: str, packages: list[str]) -> None:
    if (data.keys() != {'schema', 'arch', 'state', 'repository', 'subjects'}
            or data['schema'] != 'acceptance/v1' or data['arch'] != arch
            or not isinstance(data['repository'], dict) or not isinstance(data['subjects'], dict)
            or not set(packages) <= data['subjects'].keys()):
        raise ValueError('wrong acceptance manifest')


def _index(store: objects.Readable, root: objects.Object) -> dict:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'manifest.json'
        objects.fetch(store, root, path)
        return read_json(path)


def _references(root: objects.Object, data: dict, packages: list[str]) -> set[objects.Object]:
    refs = {root, objects.Object(**data['state'])}
    for entries in [data['repository'], *(data['subjects'][name] for name in packages)]:
        refs.update(objects.Object(**entry) for entry in entries.values())
    return refs


def inventory(store: objects.Readable, root: objects.Object) -> set[objects.Object]:
    """Retain every subject for retries, including packages outside the active batch."""
    data = _index(store, root)
    packages = list(data['subjects'])
    _validate_request(data['arch'], packages)
    _validate_index(data, data['arch'], packages)
    return _references(root, data, packages)


def batch_objects(store: objects.Readable, root: objects.Object, arch: str,
                  packages: list[str]) -> set[objects.Object]:
    """The trusted scheduler supplies both the sealed index and the assigned batch."""
    _validate_request(arch, packages)
    data = _index(store, root)
    _validate_index(data, arch, packages)
    return _references(root, data, packages)


def materialize(store: objects.Readable, root: objects.Object, arch: str, packages: list[str],
                destination: Path) -> int:
    """Restore the existing accept-batch layout atomically. Return actual transferred bytes."""
    _validate_request(arch, packages)
    if destination.exists():
        raise FileExistsError(destination)
    reader = _Reader(store)
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        temporary = Path(directory)
        index = temporary / 'manifest.json'
        reader.fetch(asdict(root), index)
        data = read_json(index)
        _validate_index(data, arch, packages)

        target = temporary / 'acceptance'
        checkpoint = target / 'transaction/state.json'
        reader.fetch(data['state'], checkpoint)
        state = load_state(checkpoint)
        if arch not in state.get('repositories', {}) or data['subjects'].keys() != state['builds'].keys():
            raise ValueError('wrong acceptance subjects')
        repo = target / 'repository' / arch
        for name, entry in data['repository'].items():
            if not (_safe_file(name, 'repodata', '') or
                    (_safe_file(name, '.', '.rpm') and not name.endswith('.src.rpm'))):
                raise ValueError('invalid repository path')
            reader.fetch(entry, repo / name)
        if digest(repo / 'repodata/repomd.xml') != state['repositories'][arch]:
            raise ValueError('invalid sealed repository')
        for package in packages:
            _materialize_subject(reader, target, package, arch, state['builds'][package], data['subjects'][package])
        target.rename(destination)
    return reader.size
