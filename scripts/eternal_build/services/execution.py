"""Drive a transaction through complete waves, sealing, acceptance and export."""

import argparse
import os
from pathlib import Path
import sys
from typing import Protocol

from eternal_build.adapters.local import LocalExecutor
from eternal_build.adapters.repository import load_state
from eternal_build.domain.requests import Advance, Execute, Export
from eternal_build.services import bootstrap, publication, transaction


class Executor(Protocol):
    """Returning means every requested worker completed. Any failure stops advancement."""

    def build_wave(self, state_path: Path) -> None: ...
    def accept(self, state_path: Path, repository: Path) -> None: ...


def build(args: Execute, executor: Executor | None = None) -> None:
    if args.max_waves < 1:
        raise ValueError('max-waves must be positive')
    executor = executor or LocalExecutor(args.artifacts, args.cache, args.rpmx)
    state = load_state(args.state)
    if not state['pending'] and not state['builds']:
        return
    for iteration in range(args.max_waves):
        if not state['pending']:
            break
        executor.build_wave(args.state)
        transaction.advance(Advance(state=args.state, artifacts=args.artifacts, cache=args.cache,
                                    final=iteration == args.max_waves - 1))
        state = load_state(args.state)
    repository = args.artifacts / 'acceptance-repository'
    transaction.seal(Export(state=args.state, artifacts=args.artifacts, output=repository))
    executor.accept(args.state, repository)
    publication.pack(Export(state=args.state, artifacts=args.artifacts, output=args.output))


def main():
    if sys.argv[1:2] == ['--empty-baseline']:
        # An explicit bootstrap cannot inherit a published URL or release destination.
        bootstrap.main(sys.argv[2:])
        return
    parser = argparse.ArgumentParser(description=__doc__,
                                     epilog='Clean bootstrap: build-waves.py --empty-baseline [--plan-only]')
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--artifacts', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--cache', type=Path, default=Path.home() / '.cache/rpmx/cas')
    parser.add_argument('--rpmx', default=os.environ.get('RPMX', 'rpmx'))
    parser.add_argument('--max-waves', type=int, default=32)
    args = parser.parse_args()
    os.environ['RPMX'] = args.rpmx
    build(Execute(**vars(args)))
