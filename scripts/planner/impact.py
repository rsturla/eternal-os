"""Compare only the RPM interfaces available to a consumer."""

from collections.abc import Iterable
import hashlib
import json
import re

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
    sonames = re.findall(r'\(SONAME\).*?\[([^\]]+)\]', report)
    counts = re.findall(r"Symbol table '.dynsym' contains (\d+) entries:", report)
    header = re.findall(r'^\s*(Class|Data|Machine|Flags):[ \t]*(.+)$', report, re.MULTILINE)
    if len(sonames) != 1 or len(counts) != 1 or {k for k, _ in header} != {'Class', 'Data', 'Machine', 'Flags'}:
        return None
    exports = []
    rows = 0
    for line in report.splitlines():
        fields = line.split()
        if not fields or not re.fullmatch(r'\d+:', fields[0]):
            continue
        if fields[0] != f'{rows}:':
            return None
        rows += 1
        if len(fields) < 7:
            return None
        _, _, size, kind, binding, visibility, section, *names = fields
        if section == 'UND' or binding == 'LOCAL' or visibility in ('HIDDEN', 'INTERNAL'):
            continue
        if not names:
            return None
        # Function size and address are implementation details. Data size is public.
        exports.append((names, kind, binding, visibility, '' if kind in ('FUNC', 'IFUNC') else size))
    if rows != int(counts[0]) or not exports:
        return None
    return digest([sorted(header), sonames, sorted(exports)])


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
            elif path.endswith(('.a', '.o', '.lo', '.so', '.ld', '.lds')) or '/include/' in path:
                incorporated.append(entry)
            else:
                # Generators may live anywhere, including /usr/share.
                tools.append(entry)
        result[rpm['name']] = {
            'provides': sorted(rpm['provides']),
            'contract': digest(rpm['contract']),
            'abi': digest(linked),
            'incorporated': digest(incorporated),
            'tools': digest(tools),
            'full': fingerprint([rpm], all_files),
        }
    return result


def remember(state: Transaction, provider: str, records: list[Candidate]) -> str:
    """Intern once per distinct view, including intermediate and reverted waves."""
    key = fingerprint(records, provider in state['policy'])
    state.setdefault('surfaces', {})[key] = surfaces(records, provider in state['policy'])
    return key


def affected_inputs(before: dict[str, Surface], after: dict[str, Surface],
                    locked: set[str], runtime: set[str]) -> set[str]:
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
        if old['abi'] != new['abi']:
            changes.add(f'shared library ABI ({name})')
        if explicit and old['full'] != new['full']:
            changes.add(f'explicit build input ({name})')
        if name in locked:
            if old['incorporated'] != new['incorporated']:
                changes.add(f'incorporated input ({name})')
            if old['tools'] != new['tools']:
                changes.add(f'build tool or data ({name})')
    return changes
