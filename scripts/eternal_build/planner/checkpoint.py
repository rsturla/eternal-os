"""Track candidate inputs across waves and remove stale builds before resolution."""

from eternal_build.domain.model import BuildTarget, Transaction


def candidate_inputs(state: Transaction, targets: dict[str, BuildTarget]) -> list[str]:
    # Capture ancestry now. A later wave can replace a provider and its history.
    inputs = set()
    for target in targets.values():
        for name in target['consumed']:
            if name in state['builds']:
                inputs.add(name)
                inputs.update(state['builds'][name]['candidate_inputs'])
    return sorted(inputs)


def invalidate(state: Transaction, names: set[str]) -> None:
    """Evict candidates and their consumers without changing saved input views."""
    invalid = names.copy()
    while True:
        affected = {name for name, build in state['builds'].items()
                    if not invalid.isdisjoint(build['candidate_inputs'])}
        if affected <= invalid:
            break
        invalid.update(affected)
    state['invalidated'] = sorted(invalid)
    state['builds'] = {name: build for name, build in state['builds'].items() if name not in invalid}
    state['interfaces'] = {name: view for name, view in state['interfaces'].items() if name not in invalid}
