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
    if type(state.get('schema')) is not int or state['schema'] != 2:
        raise IncompatibleState('incompatible transaction fingerprints; start a fresh transaction')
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
    for key in ('catalog', 'builds', 'reasons'):
        if not isinstance(state.get(key), dict):
            raise InvalidState(f'invalid transaction {key}')
    catalog = state['catalog']
    for name, recipe in catalog.items():
        if not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_+.-]*', name) or not isinstance(recipe, dict):
            raise InvalidState(f'invalid recipe in transaction catalog: {name}')
    for name, reasons in state['reasons'].items():
        if (name not in catalog or not isinstance(reasons, list) or not reasons
                or not all(isinstance(reason, str) and reason for reason in reasons)):
            raise InvalidState(f'invalid rebuild reasons for {name}')
    interfaces = state.get('interfaces', {})
    if not isinstance(interfaces, dict) or not all(isinstance(value, dict) for value in interfaces.values()):
        raise InvalidState('invalid transaction interfaces')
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
    for name, build in state['builds'].items():
        if (name not in catalog or not isinstance(build, dict) or not counter(build.get('wave'))
                or build['wave'] >= state['wave']):
            raise InvalidState(f'invalid completed wave for {name}')
        targets = build.get('targets')
        if not isinstance(targets, dict) or set(targets) != set(arches):
            raise InvalidState(f'incomplete build targets for {name}')
        for arch, target in targets.items():
            if not isinstance(target, dict):
                raise InvalidState(f'invalid target for {name}/{arch}')
            if 'fingerprint' in target and interfaces.get(name, {}).get(arch) != target['fingerprint']:
                raise InvalidState(f'inconsistent interface for {name}/{arch}')
    return cast(Transaction, state)
