"""Transfer the union of locked RPM payloads for one native job."""

from collections.abc import Iterable, Mapping
from dataclasses import asdict
from pathlib import Path
import re
import tempfile

from eternal_build.adapters import objects
from eternal_build.adapters.storage import read_json, write
from eternal_build.adapters.repository import digest

PAYLOAD = re.compile(r'(sha256:[0-9a-f]{64}|sha512:[0-9a-f]{128})')


def locked(record: Path, expected: str) -> set[str]:
    """The source manifest pins rpmx's full build, sysroot and test inventory."""
    if digest(record) != expected:
        raise ValueError('input record digest mismatch')
    payloads = read_json(record).get('payloads')
    if not isinstance(payloads, list) or any(not isinstance(key, str) or not PAYLOAD.fullmatch(key)
                                             for key in payloads):
        raise ValueError('invalid locked payloads')
    return set(payloads)


def location(root: Path, key: str) -> Path:
    if not PAYLOAD.fullmatch(key):
        raise ValueError('invalid payload key')
    algorithm, checksum = key.split(':')
    directory = root / algorithm
    if directory.is_symlink() or (directory / checksum).is_symlink():
        raise ValueError('unexpected cache link')
    return directory / checksum


def verify(cache: Path, key: str) -> Path:
    path = location(cache, key)
    algorithm, checksum = key.split(':')
    if digest(path, algorithm) != checksum:
        raise ValueError('corrupt locked payload')
    return path


def stage(store: objects.Store, cache: Path, keys: Iterable[str]) -> dict[str, objects.Object]:
    """rpmx can name an RPM by SHA-512. The private store always uses SHA-256."""
    refs: dict[str, objects.Object] = {}
    by_digest: dict[str, objects.Object] = {}
    for key in sorted(set(keys)):
        path = verify(cache, key)
        checksum = digest(path)
        if checksum not in by_digest:
            by_digest[checksum] = objects.put(store, path, checksum)
        refs[key] = by_digest[checksum]
    return refs


def restore(store: objects.Readable, refs: Mapping[str, objects.Object], keys: Iterable[str], cache: Path) -> int:
    """Only fetch requested payloads. Check both the transport and the rpmx identity."""
    selected = sorted(set(keys))
    if not refs.keys() >= set(selected):
        raise ValueError('missing locked payload reference')
    cache.mkdir(parents=True, exist_ok=True)
    downloaded: dict[objects.Object, Path] = {}
    for key in selected:
        ref = refs[key]
        path = location(cache, key)
        if path.exists():
            verify(cache, key)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            temporary = location(Path(tmp), key)
            if ref in downloaded:
                temporary.parent.mkdir()
                temporary.hardlink_to(downloaded[ref])
            else:
                objects.fetch(store, ref, temporary)
            verify(Path(tmp), key)
            temporary.rename(path)
        downloaded[ref] = path
    return sum(ref.size for ref in downloaded)


def pack(directory: Path, cache: Path, keys: Iterable[str]) -> None:
    refs = stage(objects.Local(directory), cache, keys)
    write(directory / 'payloads.json', {key: asdict(ref) for key, ref in refs.items()})


def unpack(directory: Path, cache: Path, keys: set[str]) -> int:
    index = read_json(directory / 'payloads.json')
    refs = {}
    for key in keys:
        entry = index.get(key)
        if not isinstance(entry, dict) or set(entry) != {'sha256', 'size'}:
            raise ValueError('missing or invalid payload reference')
        refs[key] = objects.Object(**entry)
    return restore(objects.Local(directory), refs, keys, cache)
