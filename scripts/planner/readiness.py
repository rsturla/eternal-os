"""Resolve independent targets against one immutable repository view."""

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from itertools import product

from .graph import Probe, Resolution


def resolve_targets(packages: Sequence[str], arches: Sequence[str],
                    resolve: Callable[[str, str], Resolution], workers: int = 8) -> dict[Probe, Resolution]:
    """Keep results in plan order. Join active probes before their snapshot goes away."""
    probes = list(product(sorted(packages), arches))
    if len(probes) != len(set(probes)):
        raise ValueError('duplicate resolution target')
    if not 1 <= workers <= 8:
        raise ValueError('resolution workers must be between 1 and 8')
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {probe: pool.submit(resolve, *probe) for probe in probes}
        try:
            return {probe: task.result() for probe, task in futures.items()}
        finally:
            for task in futures.values():
                task.cancel()
