"""Read unambiguous JSON and replace checkpoints only after validation."""

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from eternal_build.domain.model import Transaction
from eternal_build.domain.state import InvalidState, validate


def readiness_lock(wave: int, package: str, arch: str) -> Path:
    return Path('readiness') / f'wave-{wave}' / package / arch / 'inputs' / f'{arch}.json'


def unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidState(f'duplicate JSON field {key}')
        result[key] = value
    return result


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise InvalidState(f'invalid JSON in {path}: {error}') from error
    if not isinstance(data, dict):
        raise InvalidState(f'expected an object in {path}')
    return data


def write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile('w', dir=path.parent, delete=False, encoding='utf-8') as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, sort_keys=True, indent=2, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            temporary.replace(path)
            directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def load_state(path: Path) -> Transaction:
    return validate(read_json(path))


def save_state(path: Path, state: Transaction) -> None:
    validate(dict(state))
    write(path, state)
