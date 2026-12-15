"""Detect repeated repair decisions within one frozen transaction."""

from pathlib import Path
import shlex

from eternal_build.domain.model import Transaction, input_view
from eternal_build.domain.state import InvalidTransition
from eternal_build.planner.graph import locked_inputs
from eternal_build.planner.impact import digest
from eternal_build.planner.index import DependencyIndex
from eternal_build.planner.report import decision


def signature(state: Transaction, indexes: list[DependencyIndex]) -> str:
    """Ignore wave numbers, RPM filenames, release counters and unrelated view entries."""
    inputs = {}
    for name, build in state['builds'].items():
        targets = {}
        for index in indexes:
            arch = index.arch
            target = build['targets'][arch]
            providers = {source: input_view(state, name, source, arch).consumed
                         for source in index.dependencies(name)}
            targets[arch] = [providers, sorted(target['consumed']), locked_inputs(state, name, arch),
                             sorted(target['requires'])]
        inputs[name] = targets
    return digest([state['interfaces'], inputs, sorted(state['pending']),
                   sorted(state.get('invalidated', [])), sorted(state.get('repairs', [])),
                   {name: sorted(reasons) for name, reasons in state['reasons'].items()}])


def record_wave(state: Transaction, indexes: list[DependencyIndex], path: Path, final: bool) -> None:
    if not state['pending']:
        return
    wave = state['wave']
    history = state.setdefault('closure_history', {})
    key = signature(state, indexes)
    if key in history or final or wave - state.get('wave_start', 0) >= 32:
        cause = f"wave {wave} repeats wave {history[key]['wave']}" if key in history else 'wave limit reached'
        command = shlex.join(['./scripts/eternal-build', 'explain', min(state['pending']), '--state', str(path)])
        raise InvalidTransition(f'rebuild closure did not settle: {cause}: {state["reasons"]}. '
                                f'Inspect the last saved checkpoint with {command}')
    history[key] = {'wave': wave, 'packages': {name: decision(state, name, indexes)
                                              for name in state['pending']}}
