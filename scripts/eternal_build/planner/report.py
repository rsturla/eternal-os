"""Offline projection of a recorded rolling transaction or bootstrap wave."""

import json

from eternal_build.adapters.storage import read_json
from eternal_build.domain.requests import Report
from eternal_build.domain.state import validate
from eternal_build.planner.graph import dependency_indexes, DependencyIndex, locked_inputs
from eternal_build.domain.model import Transaction, input_view


def decision(state: Transaction, package: str, indexes: list[DependencyIndex]) -> dict:
    reasons = state['reasons'].get(package, [])
    build = state['builds'].get(package)
    if package in state['pending']:
        action = 'build'
    elif reasons or package in state.get('blocked', {}):
        action = 'defer'
    elif package in state.get('reused_from', {}).get('packages', []):
        action = 'reuse'
    elif build:
        action = 'built'
    else:
        action = 'retain'
    targets = {}
    for index in indexes:
        arch = index.arch
        providers = {}
        locks = locked_inputs(state, package, arch)
        for name in sorted(index.dependencies(package)):
            view = input_view(state, package, name, arch)
            if view.changed:
                providers[name] = {'consumed': view.consumed, 'current': view.current,
                                   'locked': locks.get(name, []) if locks is not None else None}
        waiting = index.build_dependencies(package) & state['reasons'].keys()
        targets[arch] = {'changed': providers, 'waiting_for': sorted(waiting) if action == 'defer' else []}
    return {'action': action, 'reasons': reasons, 'targets': targets,
            'built_wave': build['wave'] if build else None,
            'blocked': state.get('blocked', {}).get(package)}


def report(args: Report) -> None:
    state = read_json(args.state)
    package = args.package
    if 'catalog' in state:
        transaction = validate(state)
        names = set(state['catalog'])
        if package and package not in names:
            raise ValueError(f'unknown recipe: {package}')
        indexes = dependency_indexes(transaction)
        plans = {name: decision(transaction, name, indexes) for name in ([package] if package else sorted(names))}
        for entry in sorted(transaction.get('closure_history', {}).values(), key=lambda item: item['wave']):
            for name, plan in entry['packages'].items():
                if name in plans:
                    plans[name].setdefault('history', []).append({'wave': entry['wave'], 'decision': plan})
        result = {'wave': state['wave'], 'checkpoint': state.get('reused_from'), 'packages': plans}
    else:
        names = set(state['candidates']) | state['missing'].keys()
        if package and package not in names:
            raise ValueError(f'unknown bootstrap recipe: {package}')
        result = {'arch': state['arch'], 'packages': {
            name: {'action': 'build' if name in state['ready'] else 'defer',
                   'missing': state['missing'].get(name, []),
                   'solver': state['unresolved'].get(name),
                   'available': state.get('available', {}).get(name, [])}
            for name in ([package] if package else sorted(names))}}
    print(json.dumps(result, sort_keys=True, indent=2))
