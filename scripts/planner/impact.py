"""Compare only the RPM interfaces available to a consumer."""

from collections.abc import Iterable
import hashlib
import json
import re

from .elf import Object, affected, parse
from .fingerprints import DOCUMENTATION, fingerprint
from .model import Candidate, Surface, Transaction


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def shared_library(path: str) -> bool:
    # Only ordinary system DSOs can be compared by their dynamic interface.
    # Plugins, compiler support libraries and interpreted modules remain tools.
    return bool(re.fullmatch(r'/(?:usr/)?lib(?:64)?/lib[^/]+\.so(?:\.[^/]+)?', path))


def dynamic_interface(report: str) -> str | None:
    """Parse wide GNU readelf output in the C locale. Reject incomplete symbol tables."""
    obj = parse(report)
    if not obj or not obj['soname'] or not obj['exports']:
        return None
    return digest([obj['target'], obj['soname'], obj['exports']])


def incompatible(old: Surface, new: Surface, consumers: dict[str, Object] | None) -> bool:
    if old['abi'] == new['abi']:
        return False
    if not old.get('layout') or old.get('layout') != new.get('layout'):
        return True
    for path, obj in old['objects'].items():
        if shared_library(path) and affected(obj, new['objects'][path], consumers):
            return True
    return False


def surfaces(records: Iterable[Candidate], all_files: bool = False) -> dict[str, Surface]:
    result: dict[str, Surface] = {}
    for rpm in records:
        linked, incorporated, tools = [], [], []
        for entry in rpm['payload']:
            path = entry[0]
            if path.startswith(DOCUMENTATION):
                continue
            if shared_library(path):
                # Fall back to the full file for unrecognised objects, including linker scripts.
                abi = rpm.get('exports', {}).get(path)
                linked.append([path, abi, *entry[2:]] if abi else entry)
            elif path.endswith(('.a', '.o', '.lo', '.so', '.ld', '.lds', '.h', '.hh', '.hpp', '.hxx')) or '/include/' in path:
                incorporated.append(entry)
            else:
                # Generators may live anywhere, including /usr/share.
                tools.append(entry)
        result[rpm['name']] = {
            'arch': rpm['arch'],
            'provides': sorted(rpm['provides']),
            'contract': digest(rpm['contract']),
            'abi': digest(linked),
            'incorporated': digest(incorporated),
            'tools': digest(tools),
            'full': fingerprint([rpm], all_files),
        }
        if 'objects' in rpm:
            surface = result[rpm['name']]
            surface['objects'] = rpm['objects']
            surface['layout'] = digest([[row[0], *row[2:]] if row[0] in rpm.get('exports', {}) else row
                                        for row in linked])
    return result


def remember(state: Transaction, provider: str, records: list[Candidate]) -> str:
    """Intern once per distinct view, including intermediate and reverted waves."""
    key = fingerprint(records, provider in state['policy'])
    state.setdefault('surfaces', {})[key] = surfaces(records, provider in state['policy'])
    return key


def affected_inputs(before: dict[str, Surface], after: dict[str, Surface],
                    locked: set[str], runtime: set[str],
                    consumers: dict[str, Object] | None = None) -> set[str]:
    """Classify changes for this consumer. A source can ship several unrelated RPMs."""
    changes = set()
    for name in before.keys() | after.keys() | locked:
        old, new = before.get(name), after.get(name)
        provides = {value for item in (old, new) if item for value in item['provides']}
        explicit = any(value.startswith('rpmx(') for value in provides)
        if name not in locked and not runtime.intersection(provides) and not explicit:
            continue
        if old is None or new is None:
            changes.add(f'RPM availability ({name})')
            continue
        if old['contract'] != new['contract'] or old['provides'] != new['provides']:
            changes.add(f'RPM contract ({name})')
        if incompatible(old, new, consumers):
            changes.add(f'shared library ABI ({name})')
        if explicit and old['full'] != new['full']:
            changes.add(f'explicit build input ({name})')
        if name in locked:
            if old['incorporated'] != new['incorporated']:
                changes.add(f'incorporated input ({name})')
    return changes
