"""Find competing build providers. Only the resolver chooses between them."""

from dataclasses import dataclass
from fnmatch import fnmatchcase

from eternal_build.domain.model import Surface, input_view
from eternal_build.planner.graph import locked_inputs
from eternal_build.planner.index import DependencyIndex


@dataclass(frozen=True)
class Choice:
    capability: str
    previous: frozenset[str]
    available: frozenset[str]

    def reason(self, selected: set[str], arch: str) -> str | None:
        current = self.available.intersection(selected)
        if not current:
            raise ValueError(f'no resolved Eternal provider for {self.capability} on {arch}')
        if current == self.previous:
            return None
        old = ', '.join(sorted(self.previous))
        new = ', '.join(sorted(current))
        return f'{self.capability} provider changed from {old} to {new} on {arch}'


def contracts(records: dict[str, Surface], capability: str) -> dict[str, str]:
    """Ignore payload-only changes when comparing alternative providers."""
    return {name: rpm['contract'] for name, rpm in records.items() if capability in rpm['provides']}


def choices(index: DependencyIndex, package: str) -> list[Choice]:
    """Compare actual offers in the consumed and current views, including rollbacks."""
    state, arch = index.state, index.arch
    target = state['catalog'][package]['targets'][arch]
    repository = target['candidate_repository']
    if repository is None:
        return []
    history = state.get('surfaces', {})
    result = []
    for capability in target['build_requires']:
        offers = index.offers.get(capability, set()) | index.removed.get(capability, set())
        providers = {source for source, _ in offers}
        if not providers.intersection(state['interfaces']):
            continue
        previous: set[str] = set()
        available: set[str] = set()
        changed = False
        for source in providers:
            view = input_view(state, package, source, arch)
            if view.current is None:
                names = {rpm['name'] for rpm in index.previous_rpms(source) if capability in rpm['provides']}
                previous.update(names)
                available.update(names)
                continue
            before = contracts(history.get(view.consumed or '', {}), capability)
            after = contracts(history.get(view.current, {}), capability)
            previous.update(before)
            available.update(after)
            changed |= before != after
        if not changed:
            continue
        allowed = {name for name in available
                   if not any(fnmatchcase(name, pattern) for pattern in repository.get('exclude', []))}
        if not allowed or len(previous | allowed) < 2:
            continue
        lock = locked_inputs(state, package, arch)
        if lock is None:
            continue  # Missing history already forces a conservative rebuild.
        installed = {name for names in lock.values() for name in names}
        old = previous & installed
        if old and (allowed != old or len(old) > 1):
            result.append(Choice(capability, frozenset(old), frozenset(allowed)))
    return result
