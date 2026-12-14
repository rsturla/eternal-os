"""Compare only the RPM interfaces available to a consumer."""

from collections.abc import Iterable
import hashlib
import json
import re

from .fingerprints import DOCUMENTATION, fingerprint
from .model import Candidate, Package, Surface, ToolTransition, Transaction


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
    return result


def remember(state: Transaction, provider: str, records: list[Candidate]) -> str:
    """Intern once per distinct view, including intermediate and reverted waves."""
    key = fingerprint(records, provider in state['policy'])
    state.setdefault('surfaces', {})[key] = surfaces(records, provider in state['policy'])
    return key


def compare_tools(old: Candidate, new: Candidate, reason: str) -> tuple[ToolTransition, list[str]]:
    """Propose only modifications to existing tool files within a single binary."""
    if (old['name'] != new['name'] or old['source'] != new['source'] or old['arch'] != new['arch']
            or old['arch'] == 'noarch' or not reason.strip()):
        raise ValueError('expected matching native RPMs and a reason')
    name = old['name']
    before, after = (surfaces([rpm])[name] for rpm in (old, new))
    if any(p.startswith('rpmx(') for p in old['provides'] + new['provides']):
        raise ValueError('portable repair capabilities cannot be exempted')
    for key in ('provides', 'contract', 'abi', 'incorporated'):
        if before[key] != after[key]:
            raise ValueError(f'expected a tool-only change, found changed {key}')
    if before['tools'] == after['tools']:
        raise ValueError('no tool changes')
    a, b = ({row[0]: row[1:] for row in rpm['payload']} for rpm in (old, new))
    for path in sorted(a.keys() | b.keys()):
        if path not in a or path not in b:
            raise ValueError(f'file inventory changed at {path}')
        if a[path][1:] != b[path][1:]:
            raise ValueError(f'permissions or link changed at {path}')
    changed = sorted(path for path in a if a[path] != b[path])
    return (ToolTransition(provider=old['source'], rpm=name, arch=old['arch'],
                           before=before['tools'], after=after['tools'], reason=reason), changed)


def tool_transitions(entries: object, catalog: dict[str, Package], arches: Iterable[str]) -> list[ToolTransition]:
    """A reviewed, directional change to one binary's tool content, never a wildcard."""
    if not isinstance(entries, list):
        raise ValueError('expected a list of tool transitions')
    result: list[ToolTransition] = []
    keys = set()
    for entry in entries:
        if (not isinstance(entry, dict) or set(entry) != ToolTransition.__required_keys__
                or not all(isinstance(v, str) and v.strip() for v in entry.values())
                or entry['provider'] not in catalog or entry['arch'] == 'noarch' or entry['arch'] not in arches
                or any(not re.fullmatch('[0-9a-f]{64}', entry[k]) for k in ('before', 'after'))
                or entry['before'] == entry['after']):
            raise ValueError(f'invalid tool transition: {entry}')
        key = entry['provider'], entry['rpm'], entry['arch']
        target = catalog[key[0]]['targets'].get(key[2])
        if target is None:
            # Single-architecture plans cannot validate or apply rules for other targets.
            continue
        if key in keys or not any(o['name'] == key[1] for o in target['outputs']):
            raise ValueError(f'duplicate or unknown tool transition: {key}')
        keys.add(key)
        result.append(ToolTransition(provider=key[0], rpm=key[1], arch=key[2], before=entry['before'],
                                     after=entry['after'], reason=entry['reason']))
    return result


def affected_inputs(before: dict[str, Surface], after: dict[str, Surface],
                    locked: set[str], runtime: set[str],
                    future_tools: Iterable[ToolTransition] = ()) -> set[str]:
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
            if old['tools'] != new['tools'] and not any(
                    rule['rpm'] == name and old.get('arch') == new.get('arch') == rule['arch']
                    and rule['before'] == old['tools'] and rule['after'] == new['tools']
                    for rule in future_tools):
                changes.add(f'build tool or data ({name})')
    return changes
