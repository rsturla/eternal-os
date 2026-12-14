"""Package invalidation and ordering over a frozen transaction."""

import fnmatch

from eternal_build.evidence.fingerprints import RPM_COMPARISON
from eternal_build.planner.impact import affected_inputs
from eternal_build.domain.model import Blocked, Consumed, Locked, LockHistory, Published, Repository, Target, Transaction, input_view


ARCHES = ('x86_64', 'aarch64')


def architectures(state: Transaction) -> list[str] | tuple[str, ...]:
    return state.get('arches', ARCHES)


def planned_provides(state: Transaction, provider: str, arch: str, repository: Repository | None,
                     *, include_removed=False) -> set[str]:
    """Potential providers for graph edges, including outputs not yet built."""
    if repository is None:
        return set()
    target = state['catalog'][provider]['targets'][arch]
    records = list(state['baseline'][arch])
    if provider in state['builds']:
        records += state['builds'][provider]['targets'][arch]['rpms']
    outputs: dict[str, set[str]] = {}
    for output in target['outputs']:
        outputs.setdefault(output['name'], set()).update(output['provides'])
    for record in records:
        if record['source'] in target['sources'] and (include_removed or record['name'] in outputs):
            outputs.setdefault(record['name'], set()).update(record['provides'])
    return {value for name, values in outputs.items()
            if not any(fnmatch.fnmatchcase(name, pattern) for pattern in repository.get('exclude', []))
            for value in values}


def input_history(state: Transaction) -> Published:
    """Keep the actual remote manifest intact for checkpoint generation checks."""
    return state.get('recovered', state.get('published', {'hashes': {}}))


def previous_inputs(state: Transaction, package: str, arch: str) -> list[str]:
    # The published lock is authoritative for indirect inputs until this
    # recipe rebuilds, even if the new recipe no longer declares them.
    providers = input_history(state).get('consumed', {}).get(package, {}).get(arch, [])
    if not isinstance(providers, list) or not all(isinstance(p, str) for p in providers):
        raise ValueError(f'invalid published inputs for {package}/{arch}')
    return sorted(set(providers).intersection(state['catalog']))


def published_inputs(state: Transaction) -> Consumed:
    """Keep the last successful lock for each unmodified recipe and arch."""
    previous = input_history(state).get('consumed', {})
    result = {name: {arch: previous_inputs(state, name, arch) for arch in targets}
              for name, targets in previous.items() if name in state['catalog']}
    for name, build in state['builds'].items():
        for arch, target in build['targets'].items():
            result.setdefault(name, {})[arch] = target['consumed']
    return result


def locked_inputs(state: Transaction, package: str, arch: str) -> Locked | None:
    """Absent evidence is distinct from an empty lock. Never inherit a rebuilt target's old lock."""
    build = state['builds'].get(package)
    if build:
        target = build['targets'][arch]
        if 'locked' not in target:
            return None
        locked = target['locked']
        consumed = target['consumed']
    else:
        published = input_history(state)
        history = published.get('locked', {}).get(package, {})
        if arch not in history:
            return None
        locked = history[arch]
        consumed = published.get('consumed', {}).get(package, {}).get(arch, [])
    if (not isinstance(locked, dict) or set(locked) != set(consumed)
            or (build and not locked.keys() <= state['catalog'].keys())
            or any(not isinstance(names, list) or not names
                   or not all(isinstance(n, str) and n for n in names)
                   or names != sorted(set(names)) for names in locked.values())):
        raise ValueError(f'invalid locked RPMs for {package}/{arch}')
    return {provider: names for provider, names in locked.items() if provider in state['catalog']}


def published_locks(state: Transaction) -> LockHistory:
    result: LockHistory = {}
    for package in state['catalog']:
        for arch in architectures(state):
            locked = locked_inputs(state, package, arch)
            if locked is None:
                continue
            if package in state['builds']:
                # A retained lock can refer to a baseline output superseded
                # by this transaction. Check both inventories before export.
                for provider, names in locked.items():
                    sources = state['catalog'][provider]['targets'][arch]['sources']
                    available = {rpm['name'] for rpm in state['baseline'][arch] if rpm['source'] in sources}
                    if provider in state['builds']:
                        available.update(rpm['name'] for rpm in state['builds'][provider]['targets'][arch]['rpms'])
                    if not available.issuperset(names):
                        raise ValueError(f'unknown locked RPMs from {provider} for {package}/{arch}')
            result.setdefault(package, {})[arch] = locked
    return result


def dependencies(state: Transaction, package: str, arch: str) -> set[str]:
    target = state['catalog'][package]['targets'][arch]
    requires = set(target['requires']) | set(target['build_requires'])
    input_capabilities: set[str] = set()
    for record in state['baseline'][arch]:
        if record['source'] in target['sources']:
            requires.update(record['requires'])
            input_capabilities.update('rpmx(' + value[len('buildinput('):] for value in record['provides'] if value.startswith('buildinput('))
    build = state['builds'].get(package)
    if build:
        requires.update(build['targets'][arch]['requires'])
    result = set()
    for provider in state['catalog']:
        provides = planned_provides(state, provider, arch, target['candidate_repository'], include_removed=True)
        if requires & provides or input_capabilities & provides or package in state['policy'].get(provider, []) or '*' in state['policy'].get(provider, []):
            result.add(provider)
    if build:
        result.update(build['targets'][arch]['consumed'])
    else:
        result.update(previous_inputs(state, package, arch))
    return result - {package}


def rebuild_reasons(state: Transaction, package: str, arch: str) -> set[str]:
    """Prefer verified binary locks over inferred build requirements after resolution."""
    locked = locked_inputs(state, package, arch)
    build = state['builds'].get(package)
    if build:
        runtime = set(build['targets'][arch]['requires'])
    else:
        sources = state['catalog'][package]['targets'][arch]['sources']
        runtime = {value for entry in state['baseline'][arch] if entry['source'] in sources
                   for value in entry['requires']}
    history = state.get('surfaces', {})
    key = (state['interfaces'] if build else state['baseline_interfaces']).get(package, {}).get(arch)
    records = history.get(key, {}) if key else {}
    constraints = None
    if records and all('clauses' in record for record in records.values()):
        constraints = {(requirement, flags, version) for record in records.values()
                       for kind, requirement, flags, version in record['clauses']
                       if kind == 'REQUIRE' and (version or int(flags) & RPM_COMPARISON)}
    consumers = None
    if records and all('objects' in record for record in records.values()):
        consumers = {f'{name}:{path}': obj for name, record in records.items()
                     for path, obj in record['objects'].items()}
    reasons = set()
    for provider in dependencies(state, package, arch):
        view = input_view(state, package, provider, arch)
        if not view.changed:
            continue
        policy = state['policy'].get(provider, [])
        before = history.get(view.consumed) if view.consumed else None
        after = history.get(view.current) if view.current else None
        if locked is None or before is None or after is None or package in policy or '*' in policy:
            reasons.add(f'{provider} changed build inputs on {arch}')
            continue
        changes = affected_inputs(before, after, set(locked.get(provider, [])), runtime, consumers, constraints)
        reasons.update(f'{provider} changed {change} on {arch}' for change in changes)
    return reasons


def next_packages(state: Transaction) -> dict[str, list[str]]:
    reasons = {name: {'recipe inputs changed'} for name in state.get('requested', []) if name not in state['builds']}
    for name in state.get('invalidated', []):
        reasons.setdefault(name, set()).add('recipe inputs changed')
    for package in state['catalog']:
        for arch in architectures(state):
            changes = rebuild_reasons(state, package, arch)
            if changes:
                reasons.setdefault(package, set()).update(changes)
    return {package: sorted(values) for package, values in sorted(reasons.items())}


def build_dependencies(state: Transaction, package: str, arch: str) -> set[str]:
    """Order builds by inputs available through their candidate repository.

    Runtime dependencies still invalidate consumers, but do not define build
    order. A recipe using only seed repositories cannot consume candidates.
    Apply the same profile filters as the resolver before matching providers.
    """
    target = state['catalog'][package]['targets'][arch]
    repository = target['candidate_repository']
    if repository is None:
        return set()
    requires = set(target['build_requires'])
    result = set()
    for provider in state['catalog']:
        if package in state['policy'].get(provider, []) or '*' in state['policy'].get(provider, []):
            result.add(provider)
        if requires & planned_provides(state, provider, arch, repository):
            result.add(provider)
    return result - {package}


def ready_packages(state: Transaction, waiting: set[str]) -> list[str]:
    """Find dependency-closed graph candidates; readiness is checked separately."""
    edges = {package: set().union(*(build_dependencies(state, package, arch) for arch in architectures(state))) & waiting
             for package in waiting}
    # A package is ready if everything it waits for can reach it. Those edges
    # form a cycle. select_wave checks which members can use existing RPMs.
    def closure(start):
        seen, pending = set(), list(edges[start])
        while pending:
            current = pending.pop()
            if current not in seen:
                seen.add(current)
                pending.extend(edges[current] - seen)
        return seen
    closures = {package: closure(package) for package in waiting}
    return sorted(package for package, providers in closures.items()
                  if all(package in closures[provider] for provider in providers))


def eligible_packages(state: Transaction, waiting: set[str]) -> list[str]:
    """Try the frozen snapshot first. Provenance repairs require provider order."""
    if state['wave'] == state.get('wave_start', 0) and not state.get('repairs'):
        return sorted(waiting)
    return ready_packages(state, waiting)


Probe = tuple[str, str]
Resolution = dict[str, object] | None


def partition(eligible: list[str], arches: list[str] | tuple[str, ...], results: dict[Probe, Resolution]
              ) -> tuple[list[str], dict[str, dict[str, dict[str, object]]]]:
    """Require an explicit outcome on every architecture before dispatch."""
    if not arches or results.keys() != {(name, arch) for name in eligible for arch in arches}:
        raise ValueError('resolution evidence does not match eligible targets')
    ready = []
    unresolved = {}
    for name in sorted(eligible):
        failures = {}
        for arch in arches:
            failure = results[name, arch]
            if failure is not None:
                failures[arch] = failure
        if failures:
            unresolved[name] = failures
        else:
            ready.append(name)
    return ready, unresolved


def decide_wave(state: Transaction, eligible: list[str], results: dict[Probe, Resolution]
                ) -> tuple[list[str], dict[str, Blocked]]:
    arches = architectures(state)
    ready, unresolved = partition(eligible, arches, results)
    blocked: dict[str, Blocked] = {}
    for name, failures in unresolved.items():
        providers = set().union(*(build_dependencies(state, name, arch) for arch in arches))
        blocked[name] = {'providers': sorted(providers), 'targets': failures}
    return ready, blocked


def bootstrap_candidates(targets: dict[str, Target], waiting: set[str],
                         available: set[str]) -> tuple[list[str], dict[str, list[str]]]:
    """Use only the capabilities present in the verified bootstrap snapshot."""
    missing = {name: sorted(set(targets[name]['build_requires']) - available)
               for name in sorted(waiting)}
    return ([name for name, needs in missing.items() if not needs],
            {name: needs for name, needs in missing.items() if needs})
