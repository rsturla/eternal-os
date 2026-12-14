"""Machine-readable timing on stderr. Never serialize arguments, URLs or subprocess output."""

from collections.abc import Iterator
from contextlib import contextmanager
import json
import sys
import time

from eternal_build.domain.model import Transaction


def event(name: str, **fields: object) -> None:
    print(json.dumps({'event': name, **fields}, sort_keys=True), file=sys.stderr, flush=True)


def identity(state: Transaction) -> dict[str, object]:
    return {'transaction': f"{state['commit']}.{state['build_release']}", 'wave': state['wave']}


@contextmanager
def operation(name: str, **fields: object) -> Iterator[None]:
    start = time.monotonic_ns()
    event('started', operation=name, **fields)
    outcome = 'completed'
    try:
        yield
    except BaseException as error:
        outcome = 'failed'
        fields['error_type'] = type(error).__name__
        raise
    finally:
        elapsed = (time.monotonic_ns() - start) // 1_000_000
        event(outcome, operation=name, duration_ms=elapsed, **fields)
