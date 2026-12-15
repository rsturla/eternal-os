"""Read-only accounting for a private staging store and an external root snapshot."""

from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path

from eternal_build.adapters import objects
from eternal_build.adapters.storage import unique_fields
from eternal_build.services import acceptance_inputs, shadow


GROUPS = {'running', 'checkpoints', 'generations', 'archive', 'rollback'}


@dataclass(frozen=True)
class Inventory:
    retained_objects: int
    retained_bytes: int
    recent_objects: int
    recent_bytes: int
    unreferenced_bytes: int
    unreferenced_keys: list[str]


def _references(store: objects.Local, entry: dict) -> set[objects.Object]:
    if not isinstance(entry, dict) or entry.keys() != {'kind', 'sha256', 'size'}:
        raise ValueError('invalid retention root')
    root = objects.Object(entry['sha256'], entry['size'])
    if entry['kind'] == 'object':
        return {root}
    if entry['kind'] == 'shadow/v1':
        return {root, *shadow.inventory(store, root).values()}
    if entry['kind'] == 'acceptance/v1':
        return acceptance_inputs.inventory(store, root)
    raise ValueError('unknown retention root kind')


def audit(store: objects.Local, snapshot: Path, *, now: int, grace: int) -> Inventory:
    """Fail on a moving snapshot, incomplete inventory or corrupt retained data."""
    if grace <= 0:
        raise ValueError('positive grace period required')
    initial = snapshot.read_bytes()
    data = json.loads(initial, object_pairs_hook=unique_fields)
    if (not isinstance(data, dict) or data.keys() != {'schema', 'revision', *GROUPS} or data['schema'] != 'retention/v1'
            or type(data['revision']) is not int or data['revision'] < 1
            or any(not isinstance(data[key], list) for key in GROUPS)):
        raise ValueError('invalid retention snapshot')
    live: set[objects.Object] = set()
    for group in sorted(GROUPS):
        for entry in data[group]:
            live.update(_references(store, entry))
    if not live:
        raise ValueError('empty retention snapshot')
    for ref in live:
        with closing(store.open(ref)) as stream:
            objects.check(stream, ref)

    recent = recent_bytes = unreferenced_bytes = 0
    keys = []
    seen = set()
    for path in (store.root / 'shadow/v1/sha256').iterdir():
        if path.is_symlink() or not path.is_file():
            raise ValueError('unexpected entry or active write in staging store')
        stat = path.stat()
        ref = objects.Object(path.name, stat.st_size)
        if ref in live:
            seen.add(ref)
        elif stat.st_mtime >= now - grace:
            recent += 1
            recent_bytes += ref.size
        else:
            keys.append(ref.key)
            unreferenced_bytes += ref.size
    if seen != live or snapshot.read_bytes() != initial:
        raise ValueError('inventory or roots changed during audit')
    return Inventory(len(live), sum(ref.size for ref in live), recent, recent_bytes,
                     unreferenced_bytes, sorted(keys))
