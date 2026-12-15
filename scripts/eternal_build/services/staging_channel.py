"""Rehearse atomic switches between immutable verified candidates in private storage."""

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import tempfile
from typing import Protocol

from eternal_build.adapters.objects import Object, Store
from eternal_build.adapters.storage import unique_fields
from eternal_build.evidence.generation import canonical
from eternal_build.services import shadow


class Pointer(Protocol):
    def read(self) -> tuple[str, bytes] | None: ...
    def replace(self, previous: str | None, body: bytes) -> bool: ...


@dataclass(frozen=True)
class Candidate:
    root: Object
    tree: str
    commit: str

    def __post_init__(self):
        if not all(re.fullmatch('[a-f0-9]{40}', value) for value in (self.tree, self.commit)):
            raise ValueError('invalid staging tree or commit')


@dataclass(frozen=True)
class Snapshot:
    version: int
    current: Candidate
    previous: Candidate | None
    fenced: bool


def _candidate(value: dict) -> Candidate:
    return Candidate(Object(**value['root']), value['tree'], value['commit'])


def _read(pointer: Pointer) -> tuple[str | None, Snapshot | None]:
    result = pointer.read()
    if result is None:
        return None, None
    tag, raw = result
    data = json.loads(raw, object_pairs_hook=unique_fields)
    previous = data['previous']
    snapshot = Snapshot(data['version'], _candidate(data['current']),
                        None if previous is None else _candidate(previous), data['fenced'])
    if (type(snapshot.version) is not int or snapshot.version < 1 or type(snapshot.fenced) is not bool
            or (snapshot.version == 1) != (snapshot.previous is None) or canonical(asdict(snapshot)) != raw):
        raise ValueError('invalid staging pointer')
    return tag, snapshot


def pin(pointer: Pointer) -> Snapshot | None:
    """Readers keep this immutable reference for the entire transaction."""
    return _read(pointer)[1]


def switch(store: Store, pointer: Pointer, parent: Snapshot | None, candidate: Candidate,
           *, rollback: bool = False) -> Snapshot:
    if parent and parent.fenced:
        raise ValueError('staging channel is fenced')
    if rollback and (not parent or candidate != parent.previous):
        raise ValueError('only the previous verified candidate can be restored')
    if parent and parent.current == candidate:
        raise ValueError('candidate is already current')
    target = Snapshot(parent.version + 1 if parent else 1, candidate,
                      parent.current if parent else None, rollback)
    tag, current = _read(pointer)
    if current == target:
        return target
    if current != parent:
        raise ValueError('stale staging parent')
    # Read back and verify every object before visibility changes. The ETag
    # fences a concurrent switch during verification, including a rollback.
    with tempfile.TemporaryDirectory() as directory:
        shadow.restore(store, candidate.root, Path(directory) / 'candidate', candidate.tree, candidate.commit)
    if not pointer.replace(tag, canonical(asdict(target))) and pin(pointer) != target:
        raise ValueError('stale staging parent')
    return target
