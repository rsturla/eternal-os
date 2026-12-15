"""Execution identities for the coordinator. These never authorize RPM reuse."""

from hashlib import sha256
import json
import re
from secrets import token_hex

_DIGEST = '[0-9a-f]{64}'
_GIT = '[0-9a-f]{40}'
_FIELDS = {
    'revision/v1': {
        'repository': '[1-9][0-9]{0,19}', 'pr': '[1-9][0-9]{0,19}',
        'head': _GIT, 'tree': _GIT, 'baseline': _DIGEST, 'policy': _DIGEST,
    },
    'assignment/v1': {
        'revision': _DIGEST, 'work': _DIGEST, 'attempt': '[0-9a-f]{32}',
        'expires': '[1-9][0-9]{0,11}',
    },
}


def canonical(record: dict[str, str]) -> bytes:
    """Accept only the flat ASCII string fields shared with the Worker."""
    if not isinstance(record, dict) or not isinstance(record.get('schema'), str):
        raise ValueError('missing identity schema')
    fields = _FIELDS.get(record['schema'])
    if not fields or record.keys() != fields.keys() | {'schema'}:
        raise ValueError('unknown identity schema or fields')
    for key, pattern in fields.items():
        if not isinstance(record[key], str) or not re.fullmatch(pattern, record[key]):
            raise ValueError(f'invalid identity field: {key}')
    return json.dumps(record, sort_keys=True, separators=(',', ':')).encode('ascii')


def digest(record: dict[str, str]) -> str:
    return sha256(canonical(record)).hexdigest()


def read(data: bytes) -> dict[str, str]:
    record = json.loads(data.decode('ascii'))
    if canonical(record) != data:
        raise ValueError('noncanonical identity')
    return record


def assign(revision: str, work: str, expires: int, *, now: int) -> dict[str, str]:
    if type(expires) is not int:
        raise ValueError('invalid expiry')
    record = {'schema': 'assignment/v1', 'revision': revision, 'work': work,
              'attempt': token_hex(16), 'expires': str(expires)}
    canonical(record)
    if type(now) is not int or now < 0 or expires <= now:
        raise ValueError('expired assignment')
    return record


def verify_assignment(record: dict[str, str], expected_digest: str, *, now: int) -> None:
    if (type(now) is not int or now < 0 or digest(record) != expected_digest or record['schema'] != 'assignment/v1'
            or int(record['expires']) <= now):
        raise ValueError('expired or mismatched assignment')
