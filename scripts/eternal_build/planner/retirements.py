"""Read-only impact analysis for source retirements and dropped binary outputs."""

from collections import defaultdict
from collections.abc import Iterable
import json
import re

from eternal_build.adapters.storage import load_state, read_json
from eternal_build.domain.model import Provider, Transaction, replaced_sources
from eternal_build.planner.graph import locked_inputs


def package_name(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_+.-]*', value))


def declarations(intent: dict, state: Transaction) -> dict[str, str | None]:
    """Bind each proposal to the exact published binary names on every architecture."""
    if (set(intent) != {'schema', 'families'} or intent['schema'] != 'retirements/v1'
            or not isinstance(intent['families'], dict)):
        raise ValueError('invalid retirement proposal')
    result = {}
    for source, family in intent['families'].items():
        if (not package_name(source) or not isinstance(family, dict) or set(family) != {'binaries', 'successor'}
                or not isinstance(family['binaries'], dict)
                or set(family['binaries']) != set(state['arches'])):
            raise ValueError(f'invalid retirement family: {source}')
        successor = family['successor']
        if successor is not None and (not package_name(successor) or successor in intent['families']):
            raise ValueError(f'invalid successor for {source}')
        found = False
        for arch in state['arches']:
            names = sorted({r['name'] for r in state['baseline'][arch] if r['source'] == source})
            if family['binaries'][arch] != names:
                raise ValueError(f'retirement inventory mismatch: {source}/{arch}')
            found |= bool(names)
        if not found:
            raise ValueError(f'unknown retirement family: {source}')
        result[source] = successor
    return result


def offers(records: Iterable[Provider]) -> set[str]:
    return {value for rpm in records for value in [rpm['name'], *rpm['provides']]}


def affected(records: list[Provider], removed: set[str]) -> list[str]:
    """Trace potential runtime users, including metapackages, through cycles."""
    users: dict[str, set[str]] = defaultdict(set)
    capabilities: dict[str, set[str]] = defaultdict(set)
    for rpm in records:
        capabilities[rpm['name']].update(offers([rpm]))
        for requirement in rpm['requires']:
            users[requirement].add(rpm['name'])
    seen = set(removed)
    todo = list(removed)
    while todo:
        for capability in capabilities[todo.pop()]:
            new = users[capability] - seen
            seen.update(new)
            todo.extend(new)
    return sorted(seen)


def analyze(state: Transaction, intent: dict, roots: list[str]) -> dict:
    if state['pending'] or state.get('blocked'):
        raise ValueError('retirement analysis requires a settled checkpoint')
    if not roots or not all(package_name(name) for name in roots):
        raise ValueError('invalid image roots')
    families = declarations(intent, state)
    replaced = replaced_sources(state)
    if replaced.intersection(families):
        raise ValueError('candidate recreates retired source')
    targets = {}
    for arch in sorted(state['arches']):
        baseline = state['baseline'][arch]
        built: list[Provider] = [rpm for build in state['builds'].values() for rpm in build['targets'][arch]['rpms']]
        current = [rpm for rpm in baseline if rpm['source'] not in replaced and rpm['source'] not in families] + built
        outputs = {(rpm['source'], rpm['name']) for rpm in built}
        dropped = [rpm for rpm in baseline if rpm['source'] in families or
                   (rpm['source'] in replaced and (rpm['source'], rpm['name']) not in outputs)]
        names = {rpm['name'] for rpm in dropped}
        locks = {}
        for name in state['catalog']:
            lock = locked_inputs(state, name, arch)
            if lock is not None:
                matches = {binary for binaries in lock.values() for binary in binaries if binary in names}
                if matches:
                    locks[name] = sorted(matches)
        available = offers(current)
        lost = offers(dropped) - available
        touched = affected(baseline + built, names)
        for source, successor in families.items():
            if not successor:
                continue
            required = offers(rpm for rpm in baseline if rpm['source'] == source)
            supplied = offers(rpm for rpm in current if rpm['source'] == successor)
            if required and not supplied:
                raise ValueError(f'missing successor {successor} for {source}/{arch}')
            if required and required.isdisjoint(supplied):
                raise ValueError(f'unrelated successor {successor} for {source}/{arch}')
        missing = {rpm['name']: sorted(lost.intersection(rpm['requires'])) for rpm in current
                   if not lost.isdisjoint(rpm['requires'])}
        targets[arch] = {
            'removed': [{'source': source, 'binary': binary} for source, binary in
                        sorted({(rpm['source'], rpm['name']) for rpm in dropped})],
            'absent_families': sorted({rpm['source'] for rpm in dropped} - {rpm['source'] for rpm in current}),
            'lost_capabilities': sorted(lost), 'locked_consumers': locks,
            'affected': touched, 'unresolved': missing,
            'affected_roots': sorted(set(roots).intersection(touched)),
            'missing_roots': sorted(set(roots) - available),
        }
    return {'schema': 'retirement-report/v1', 'successors': families, 'targets': targets}


def report(args) -> None:
    intent = read_json(args.intent) if args.intent else {'schema': 'retirements/v1', 'families': {}}
    result = analyze(load_state(args.state), intent, args.root or ['eternal-base'])
    print(json.dumps(result, sort_keys=True, indent=2))
