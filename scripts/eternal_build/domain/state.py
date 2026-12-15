"""Invariants at transaction boundaries. RPM and receipt checks stay with their owners."""

import re
from typing import cast

from .model import Transaction


class InvalidState(ValueError):
    """The checkpoint cannot describe a coherent transaction."""


class IncompatibleState(InvalidState):
    """A different version of the planner wrote this state."""


class InvalidTransition(ValueError):
    """The operation cannot proceed from this phase."""


def counter(value: object) -> bool:
    return type(value) is int and value >= 0


def validate(state: dict) -> Transaction:
    if type(state.get('schema')) is not int or state['schema'] != 3:
        raise IncompatibleState('incompatible transaction schema; start a fresh transaction')
    for key in ('commit', 'tree'):
        if not isinstance(state.get(key), str) or not state[key]:
            raise InvalidState(f'missing transaction {key}')
    for key in ('wave', 'build_release', 'wave_start'):
        if not counter(state.get(key, 0 if key == 'wave_start' else None)):
            raise InvalidState(f'invalid transaction {key}')
    if state.get('wave_start', 0) > state['wave']:
        raise InvalidState('wave start exceeds current wave')
    arches = state.get('arches')
    if (not isinstance(arches, list) or not arches or any(a not in ('x86_64', 'aarch64') for a in arches)
            or len(set(arches)) != len(arches)):
        raise InvalidState('invalid transaction architectures')
    for key in ('catalog', 'builds', 'reasons', 'published', 'baseline', 'policy', 'interfaces', 'baseline_interfaces'):
        if not isinstance(state.get(key), dict):
            raise InvalidState(f'invalid transaction {key}')
    catalog = state['catalog']
    validate_catalog(state, arches)
    if 'recovered' in state:
        validate_recovered(state, arches)
    for name, reasons in state['reasons'].items():
        if (name not in catalog or not isinstance(reasons, list) or not reasons
                or not all(isinstance(reason, str) and reason for reason in reasons)):
            raise InvalidState(f'invalid rebuild reasons for {name}')
    pending = state.get('pending')
    if (not isinstance(pending, list) or any(not isinstance(p, str) or p not in catalog for p in pending)
            or len(set(pending)) != len(pending) or not set(pending) <= state['reasons'].keys()
            or (pending and 'repositories' in state)):
        raise InvalidState('inconsistent pending wave checkpoint')
    if 'repositories' in state:
        sealed = state['repositories']
        if not isinstance(sealed, dict) or set(sealed) != set(arches) or not all(
                isinstance(value, str) and value for value in sealed.values()):
            raise InvalidState('invalid sealed repository identities')
    invalidated = state.get('invalidated', [])
    if (not isinstance(invalidated, list) or any(not isinstance(p, str) or p not in catalog for p in invalidated)
            or (invalidated and not pending) or not set(invalidated).isdisjoint(state['builds'])):
        raise InvalidState('inconsistent invalidated packages')
    validate_history(state)
    validate_builds(state, arches)
    return cast(Transaction, state)


def validate_history(state: dict) -> None:
    history = state.get('closure_history', {})
    if not isinstance(history, dict) or len(history) > 32:
        raise InvalidState('invalid closure history')
    seen: set[int] = set()
    for key, entry in history.items():
        if (not isinstance(key, str) or not re.fullmatch('[0-9a-f]{64}', key)
                or not isinstance(entry, dict) or not counter(entry.get('wave'))
                or not state.get('wave_start', 0) < entry['wave'] <= state['wave']
                or entry['wave'] in seen or not isinstance(entry.get('packages'), dict)
                or not entry['packages'] or any(name not in state['catalog'] or not isinstance(plan, dict)
                                               for name, plan in entry['packages'].items())):
            raise InvalidState('invalid closure history entry')
        seen.add(entry['wave'])


def validate_recovered(state: dict, arches: list[str]) -> None:
    """Recovered history may be partial, but every saved target must be complete."""
    history = state['recovered']
    if (not isinstance(history, dict) or not all(isinstance(history.get(k), dict)
            for k in ('hashes', 'locked', 'consumed'))
            or not isinstance(state['published'].get('hashes'), dict)
            or history['hashes'].keys() != state['published']['hashes'].keys()
            or not all(isinstance(h, str) and h for h in history['hashes'].values())
            or not history['locked'] or history['locked'].keys() != history['consumed'].keys()):
        raise InvalidState('invalid recovered history')
    for name, targets in history['locked'].items():
        providers = history['consumed'][name]
        if (name not in state['catalog'] or not isinstance(targets, dict) or not targets
                or not isinstance(providers, dict) or targets.keys() != providers.keys()
                or not targets.keys() <= set(arches)):
            raise InvalidState(f'invalid recovered targets for {name}')
        for arch, lock in targets.items():
            if (not isinstance(lock, dict) or not lock or sorted(lock) != providers[arch]
                    or not lock.keys() <= state['catalog'].keys()
                    or any(not isinstance(names, list) or not names
                           or not all(isinstance(n, str) and n for n in names)
                           or names != sorted(set(names)) for names in lock.values())):
                raise InvalidState(f'invalid recovered lock for {name}/{arch}')


def validate_catalog(state: dict, arches: list[str]) -> None:
    catalog = state['catalog']
    if set(state['baseline']) != set(arches) or not all(
            isinstance(entries, list) and all(isinstance(entry, dict) for entry in entries)
            for entries in state['baseline'].values()):
        raise InvalidState('invalid baseline metadata')
    requested = state.get('requested')
    if not isinstance(requested, list) or any(not isinstance(p, str) or p not in catalog for p in requested):
        raise InvalidState('invalid requested recipes')
    for name, recipe in catalog.items():
        if not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_+.-]*', name) or not isinstance(recipe, dict):
            raise InvalidState(f'invalid recipe in transaction catalog: {name}')
        if not isinstance(recipe.get('hash'), str) or not recipe['hash']:
            raise InvalidState(f'missing recipe hash for {name}')
        plans = recipe.get('targets')
        if not isinstance(plans, dict) or set(plans) != set(arches):
            raise InvalidState(f'incomplete recipe targets for {name}')
        for arch, plan in plans.items():
            if not isinstance(plan, dict) or any(not isinstance(plan.get(key), list)
                    for key in ('sources', 'outputs', 'provides', 'requires', 'build_requires')):
                raise InvalidState(f'invalid recipe target for {name}/{arch}')


def validate_builds(state: dict, arches: list[str]) -> None:
    catalog = state['catalog']
    interfaces = state['interfaces']
    if set(interfaces) != set(state['builds']) or not all(isinstance(value, dict) for value in interfaces.values()):
        raise InvalidState('invalid transaction interfaces')
    for name, build in state['builds'].items():
        if (name not in catalog or not isinstance(build, dict) or not counter(build.get('wave'))
                or build['wave'] >= state['wave']):
            raise InvalidState(f'invalid completed wave for {name}')
        if not isinstance(build.get('view'), dict):
            raise InvalidState(f'missing build view for {name}')
        inputs = build.get('candidate_inputs')
        if (not isinstance(inputs, list) or any(not isinstance(p, str) or p not in state['builds'] for p in inputs)
                or inputs != sorted(set(inputs))):
            raise InvalidState(f'invalid candidate inputs for {name}')
        targets = build.get('targets')
        if not isinstance(targets, dict) or set(targets) != set(arches):
            raise InvalidState(f'incomplete build targets for {name}')
        for arch, target in targets.items():
            if not isinstance(target, dict):
                raise InvalidState(f'invalid target for {name}/{arch}')
            consumed = target.get('consumed')
            if not isinstance(consumed, list) or not all(isinstance(provider, str) for provider in consumed):
                raise InvalidState(f'invalid consumed providers for {name}/{arch}')
            if not set(consumed).intersection(build['view']).issubset(inputs):
                raise InvalidState(f'missing candidate inputs for {name}/{arch}')
            validate_inventory(name, arch, target.get('rpms'))
            if (not isinstance(target.get('fingerprint'), str) or not target['fingerprint']
                    or interfaces[name].get(arch) != target['fingerprint']):
                raise InvalidState(f'inconsistent interface for {name}/{arch}')


def validate_inventory(name: str, arch: str, rpms: object) -> None:
    if not isinstance(rpms, list) or not rpms:
        raise InvalidState(f'empty RPM inventory for {name}/{arch}')
    files: set[str] = set()
    for rpm in rpms:
        if (not isinstance(rpm, dict) or not isinstance(rpm.get('file'), str)
                or not re.fullmatch(r'[^/\\]+[.]rpm', rpm['file']) or rpm['file'] in files
                or not isinstance(rpm.get('sha256'), str) or not re.fullmatch('[a-f0-9]{64}', rpm['sha256'])):
            raise InvalidState(f'invalid RPM inventory for {name}/{arch}')
        files.add(rpm['file'])
