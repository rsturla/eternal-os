"""Drive a transaction through complete waves, sealing, acceptance and export."""

from pathlib import Path
from typing import Protocol

from eternal_build.adapters.local import LocalExecutor
from eternal_build.adapters.repository import load_state
from eternal_build.domain.requests import Advance, Execute, Export
from eternal_build.services import publication, transaction


class Executor(Protocol):
    """Returning means every requested worker completed. Any failure stops advancement."""

    def build_wave(self, state_path: Path) -> None: ...
    def accept(self, state_path: Path, repository: Path) -> None: ...


def build(args: Execute, executor: Executor | None = None) -> None:
    if args.max_waves < 1:
        raise ValueError('max-waves must be positive')
    executor = executor or LocalExecutor(args.artifacts, args.cache, args.rpmx, args.previous_candidate)
    state = load_state(args.state)
    if args.previous_candidate and not state.get('reused_from'):
        raise ValueError('--previous-candidate requires a resumed transaction')
    if not state['pending'] and not state['builds']:
        return
    for iteration in range(args.max_waves):
        if not state['pending']:
            break
        executor.build_wave(args.state)
        transaction.advance(Advance(rpmx=args.rpmx, state=args.state, artifacts=args.artifacts, cache=args.cache,
                                    final=iteration == args.max_waves - 1))
        state = load_state(args.state)
    repository = args.artifacts / 'acceptance-repository'
    transaction.seal(Export(rpmx=args.rpmx, state=args.state, artifacts=args.artifacts, output=repository))
    executor.accept(args.state, repository)
    publication.pack(Export(state=args.state, artifacts=args.artifacts, output=args.output))
