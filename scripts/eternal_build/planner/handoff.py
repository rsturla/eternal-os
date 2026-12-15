"""Export a frozen planner decision for scheduling, without exposing the dependency graph."""

from hashlib import sha256
import json
from pathlib import Path
import re
import sys

from eternal_build.adapters.storage import unique_fields
from eternal_build.domain.state import validate


def encode(path: Path, revision: str) -> bytes:
    """The caller supplies the trusted transaction revision. Bind the exact checkpoint bytes."""
    if not re.fullmatch('[0-9a-f]{64}', revision):
        raise ValueError('invalid transaction revision')
    raw = path.read_bytes()
    state = validate(json.loads(raw, object_pairs_hook=unique_fields))
    pending = sorted(state['pending'])
    if set(state.get('blocked', {})).intersection(pending):
        raise ValueError('blocked packages cannot be scheduled')
    if state.get('blocked') and not pending:
        raise ValueError('unresolved packages without a ready wave')
    decision: dict[str, object]
    if pending:
        snapshot = state.get('snapshot', '')
        if not re.fullmatch('[0-9a-f]{64}', snapshot):
            raise ValueError('missing frozen repository snapshot')
        decision = {'action': 'build', 'snapshot': snapshot, 'packages': pending}
    elif 'repositories' in state:
        if any(not re.fullmatch('[0-9a-f]{64}', value) for value in state['repositories'].values()):
            raise ValueError('invalid acceptance repository')
        decision = {'action': 'accept', 'repositories': state['repositories'],
                    'packages': sorted(state['builds'])}
    else:
        decision = {'action': 'seal' if state['builds'] else 'empty'}
    result = {'schema': 'wave/v1', 'revision': revision, 'checkpoint': sha256(raw).hexdigest(),
              'wave': state['wave'], 'arches': sorted(state['arches']), 'decision': decision}
    return json.dumps(result, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def handoff(args) -> None:
    sys.stdout.buffer.write(encode(args.state, args.revision))
