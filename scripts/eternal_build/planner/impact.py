"""Compare only the RPM interfaces available to a consumer."""

from collections.abc import Iterable
import hashlib
from importlib import import_module
import json
import re

from eternal_build.domain.elf import Object
from eternal_build.planner.index import intermediate_views, sonames
from eternal_build.evidence.elf import binding_change, parse
from eternal_build.evidence.fingerprints import DOCUMENTATION, fingerprint
from eternal_build.domain.model import Candidate, Surface, Transaction, replaced_sources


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
    return digest([obj['target'], obj['soname'], obj['needed'], obj['exports']])


def abi_change(old: Surface, new: Surface, consumers: dict[str, Object] | None) -> str | None:
    if old['abi'] == new['abi']:
        return None
    if not old.get('layout') or old.get('layout') != new.get('layout'):
        return 'library layout changed or unavailable'
    for path, obj in sorted(old['objects'].items()):
        if shared_library(path):
            reason = binding_change(obj, new['objects'][path], consumers)
            if reason:
                return f'{path} ({reason})'
    return None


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
            'clauses': [list(row) for row in rpm['contract']],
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


Clause = tuple[str, str, str]


def satisfies(requirement: Clause, offers: set[Clause]) -> bool:
    """Let librpm compare a versioned requirement with concrete capabilities."""
    name, flags, version = requirement
    if not version or '-' in version:
        # Fingerprints omit the local release. Never guess about release pins.
        return False
    try:
        rpm = import_module('rpm')
    except ImportError:
        return False
    required = rpm.ds((name, int(flags), version), rpm.RPMTAG_REQUIRENAME)
    return any(required.Compare(rpm.ds((cap, int(bits), evr), rpm.RPMTAG_PROVIDENAME))
               for cap, bits, evr in offers if cap == name and evr)


def contract_changed(old: Surface, new: Surface, constraints: set[Clause] | None) -> bool:
    if old['contract'] == new['contract'] and old['provides'] == new['provides']:
        return False
    if ('clauses' not in old or 'clauses' not in new
            or not set(old['provides']).issubset(new['provides'])):
        return True

    def offers(surface: Surface) -> set[Clause]:
        return {(name, flags, version) for kind, name, flags, version in surface['clauses']
                if kind == 'PROVIDE'}

    current = offers(new)
    changed = {name for name, _, _ in offers(old) - current}
    if constraints is None:
        return bool(changed)
    return any(not satisfies(req, current) for req in constraints if req[0] in changed)


def affected_inputs(before: dict[str, Surface], after: dict[str, Surface],
                    locked: set[str], runtime: set[str],
                    consumers: dict[str, Object] | None = None,
                    constraints: set[Clause] | None = None) -> set[str]:
    """Classify changes for this consumer. A source can ship several unrelated RPMs."""
    changes = set()
    needed = {library for obj in (consumers or {}).values() for library in obj['needed']}
    for name in before.keys() | after.keys() | locked:
        old, new = before.get(name), after.get(name)
        provides = {value for item in (old, new) if item for value in item['provides']}
        explicit = any(value.startswith('rpmx(') for value in provides)
        linked = old is not None and not needed.isdisjoint(sonames([old]))
        if name not in locked and not runtime.intersection(provides) and not explicit and not linked:
            continue
        # A new alternative cannot break an existing runtime requirement.
        # Direct build requirements follow the resolver's stream choice.
        if old is None and new is not None and name not in locked and not explicit:
            continue
        if old is None or new is None:
            changes.add(f'RPM availability ({name})')
            continue
        if contract_changed(old, new, constraints):
            changes.add(f'RPM contract ({name})')
        if reason := abi_change(old, new, consumers):
            changes.add(f'shared library ABI ({name}) {reason}')
        if explicit and old['full'] != new['full']:
            changes.add(f'explicit build input ({name})')
        if name in locked:
            if old['incorporated'] != new['incorporated']:
                changes.add(f'incorporated input ({name})')
    return changes


def library_exports(records: Iterable[Surface], *, alternatives: bool = False) -> dict[str, set[str]]:
    """Prior providers could supply any export. Every current alternative must supply it."""
    result: dict[str, set[str]] = {}
    for surface in records:
        for path, obj in surface.get('objects', {}).items():
            soname = obj['soname']
            if not soname or not shared_library(path):
                continue
            if alternatives and soname in result:
                result[soname].intersection_update(obj['exports'])
            else:
                result.setdefault(soname, set()).update(obj['exports'])
    return result


def verify_linkage(state: Transaction) -> None:
    """Check retained and rebuilt objects against the final system library set."""
    history = state.get('surfaces', {})
    for arch in state['arches']:
        baseline = {name: state['baseline_interfaces'].get(name, {}).get(arch, '') for name in state['catalog']}
        current = {name: state['interfaces'].get(name, {}).get(arch, key) for name, key in baseline.items()}

        def records(keys: Iterable[str]) -> Iterable[Surface]:
            for key in keys:
                yield from history.get(key, {}).values()

        previous = library_exports(records(baseline.values()))
        libraries = library_exports(records(current.values()), alternatives=True)
        for package, key in sorted(current.items()):
            objects = {f'{name}:{path}': obj for name, surface in history.get(key, {}).items()
                       for path, obj in surface.get('objects', {}).items()}
            if not objects:
                continue
            prior: dict[str, set[str]] = {}
            if package in state.get('builds', {}):
                prior = library_exports(surface for _, view in intermediate_views(state, package, arch)
                                        for surface in (view or {}).values())
            for path, obj in sorted(objects.items()):
                for library in obj['needed']:
                    if (library in previous or library in prior) and library not in libraries:
                        raise ValueError(f'{arch} {path} still needs removed library {library}')
                    if library not in libraries:
                        continue
                    missing = {name for name, owner in obj['required'].items()
                               if owner == library and name not in libraries[library]}
                    # Unversioned symbols carry no explicit owner. Fail if the
                    # previous direct provider lost one and no direct provider remains.
                    exports = previous.get(library, set()) | prior.get(library, set())
                    lost = exports.difference(libraries[library])
                    for name in lost.intersection(obj['imports']).difference(obj['weak']):
                        if not any(name in libraries.get(dep, set()) for dep in obj['needed']):
                            missing.add(name)
                    if missing:
                        raise ValueError(f'{arch} {path} needs unavailable symbols from {library}: {sorted(missing)}')


def verify_capabilities(state: Transaction) -> None:
    """Reject dangling RPM requirements for capabilities the release removes."""
    replaced = replaced_sources(state)
    for arch in state['arches']:
        baseline = state['baseline'][arch]
        current = [record for record in baseline if record['source'] not in replaced]
        current.extend(rpm for build in state['builds'].values() for rpm in build['targets'][arch]['rpms'])
        available = {name for record in current for name in record['provides']}
        removed = {name for record in baseline for name in record['provides']} - available
        for package, build in state['builds'].items():
            if not build.get('view') or not any(rpm['requires'] for rpm in build['targets'][arch]['rpms']):
                continue
            for provider, records in intermediate_views(state, package, arch):
                if records is None:
                    raise ValueError(f'{arch} {package} lacks intermediate evidence for {provider}')
                offers = {value for item in records.values() for value in item['provides']}
                for rpm in build['targets'][arch]['rpms']:
                    missing = offers.intersection(rpm['requires']) - available
                    if missing:
                        raise ValueError(f'{arch} {rpm["name"]} needs removed RPM capabilities: {sorted(missing)}')
        for record in current:
            missing = removed.intersection(record['requires'])
            if missing:
                raise ValueError(f'{arch} {record["name"]} needs removed RPM capabilities: {sorted(missing)}')
