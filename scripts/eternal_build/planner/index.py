"""Capability lookups for one frozen repository view and architecture."""

from collections import defaultdict
from collections.abc import Iterable, Iterator
from fnmatch import fnmatchcase

from eternal_build.domain.model import Provider, Published, Repository, Transaction


def input_history(state: Transaction) -> Published:
    """Keep the actual remote manifest intact for checkpoint generation checks."""
    return state.get('recovered', state.get('published', {'hashes': {}}))


def previous_inputs(state: Transaction, package: str, arch: str) -> list[str]:
    providers = input_history(state).get('consumed', {}).get(package, {}).get(arch, [])
    if not isinstance(providers, list) or not all(isinstance(p, str) for p in providers):
        raise ValueError(f'invalid published inputs for {package}/{arch}')
    return sorted({p for p in providers if p in state['catalog']})


def intermediate_offers(state: Transaction, package: str, arch: str) -> Iterator[tuple[str, set[str] | None]]:
    """Only the consumer's own frozen view can attest to an intermediate provider."""
    history = state.get('surfaces', {})
    for name, view in state['builds'][package]['view'].items():
        key = view.get(arch)
        if name == package or not key or key == state['interfaces'][name][arch]:
            continue
        surfaces = history.get(key)
        yield name, (None if surfaces is None else
                     {offer for record in surfaces.values() for offer in record['provides']})


class DependencyIndex:
    """Discard before changing the catalog, baseline or completed builds."""

    def __init__(self, state: Transaction, arch: str):
        self.state = state
        self.arch = arch
        self.baseline: dict[str, list[Provider]] = defaultdict(list)
        self.policy: dict[str, set[str]] = defaultdict(set)
        # Keep the binary name for per-consumer repository exclusions.
        self.offers: dict[str, set[tuple[str, str]]] = defaultdict(set)
        self.removed: dict[str, set[tuple[str, str]]] = defaultdict(set)
        for record in state['baseline'][arch]:
            self.baseline[record['source']].append(record)
        for name, recipe in state['catalog'].items():
            for consumer in state['policy'].get(name, []):
                self.policy[consumer].add(name)
            target = recipe['targets'][arch]
            outputs = {output['name'] for output in target['outputs']}
            for output in target['outputs']:
                for capability in output['provides']:
                    self.offers[capability].add((name, output['name']))
            records = self.previous_rpms(name)
            if name in state['builds']:
                records.extend(r for r in state['builds'][name]['targets'][arch]['rpms']
                               if r['source'] in target['sources'])
            for rpm in records:
                offers = self.offers if rpm['name'] in outputs else self.removed
                for capability in rpm['provides']:
                    offers[capability].add((name, rpm['name']))

    def previous_rpms(self, package: str) -> list[Provider]:
        sources = self.state['catalog'][package]['targets'][self.arch]['sources']
        return [rpm for source in sources for rpm in self.baseline.get(source, ())]

    def runtime(self, package: str) -> set[str]:
        build = self.state['builds'].get(package)
        if build:
            return set(build['targets'][self.arch]['requires'])
        return {value for rpm in self.previous_rpms(package) for value in rpm['requires']}

    def providers(self, requires: Iterable[str], repository: Repository | None,
                  *, include_removed: bool) -> set[str]:
        if repository is None:
            return set()
        exclude = repository.get('exclude', [])
        tables = (self.offers, self.removed) if include_removed else (self.offers,)
        return {name for capability in requires for table in tables
                for name, binary in table.get(capability, ())
                if not exclude or not any(fnmatchcase(binary, pattern) for pattern in exclude)}

    def build_dependencies(self, package: str) -> set[str]:
        """Order only by build inputs that the candidate repository can supply."""
        target = self.state['catalog'][package]['targets'][self.arch]
        repo = target['candidate_repository']
        if repo is None:
            return set()
        result = self.providers(target['build_requires'], repo, include_removed=False)
        result.update(self.policy.get(package, ()), self.policy.get('*', ()))
        return result - {package}

    def dependencies(self, package: str) -> set[str]:
        """Invalidation also includes lost outputs, runtime needs and locked inputs."""
        target = self.state['catalog'][package]['targets'][self.arch]
        requires = set(target['requires']) | set(target['build_requires'])
        for rpm in self.previous_rpms(package):
            requires.update(rpm['requires'])
            requires.update('rpmx(' + value.removeprefix('buildinput(')
                            for value in rpm['provides'] if value.startswith('buildinput('))
        build = self.state['builds'].get(package)
        if build:
            requires.update(build['targets'][self.arch]['requires'])
        result = self.providers(requires, target['candidate_repository'], include_removed=True)
        result.update(self.policy.get(package, ()), self.policy.get('*', ()))
        if build:
            result.update(build['targets'][self.arch]['consumed'])
            # Generated runtime requirements may have no build lock. Never
            # advertise superseded capabilities to the readiness solver.
            runtime = self.runtime(package)
            if runtime:
                result.update(name for name, offers in intermediate_offers(self.state, package, self.arch)
                              if offers is None or not runtime.isdisjoint(offers))
        else:
            result.update(previous_inputs(self.state, package, self.arch))
        return result - {package}

    def consumers(self) -> dict[str, set[str]]:
        """Reverse only edges whose provider has a candidate in this snapshot."""
        result: dict[str, set[str]] = defaultdict(set)
        candidates = self.state['interfaces'].keys()
        for name in self.state['catalog']:
            for provider in self.dependencies(name) & candidates:
                result[provider].add(name)
        return result
