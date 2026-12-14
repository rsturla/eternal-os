"""Resolve independent targets against one immutable repository view."""

from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from itertools import product
import os

from eternal_build.planner.graph import Probe, Resolution, bootstrap_candidates, partition
from eternal_build.domain.model import Target


def resolve_targets(packages: Sequence[str], arches: Sequence[str],
                    resolve: Callable[[str, str], Resolution], workers: int | None = None) -> dict[Probe, Resolution]:
    """Sort by package, then profile architecture order. Join active probes before their snapshot goes away."""
    probes = list(product(sorted(packages), arches))
    if len(probes) != len(set(probes)):
        raise ValueError('duplicate resolution target')
    if workers is None:
        value = os.environ.get('ETERNAL_RESOLVE_WORKERS', '8')
        try:
            workers = int(value)
        except ValueError as error:
            raise ValueError('ETERNAL_RESOLVE_WORKERS must be an integer from 1 to 8') from error
    if not 1 <= workers <= 8:
        raise ValueError('ETERNAL_RESOLVE_WORKERS must be an integer from 1 to 8')
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {probe: pool.submit(resolve, *probe) for probe in probes}
        try:
            wait(futures.values(), return_when=FIRST_EXCEPTION)
        finally:
            # Cancel queued work. Exiting the pool joins all running probes.
            for task in futures.values():
                task.cancel()
    failures = [(probe, task.exception()) for probe, task in futures.items()
                if not task.cancelled() and task.exception() is not None]
    if failures:
        details = '\n'.join(f'{name}/{arch}: {error}' for (name, arch), error in failures)
        raise RuntimeError(f'input resolution failed:\n{details}') from failures[0][1]
    return {probe: task.result() for probe, task in futures.items()}


def bootstrap_wave(arch: str, targets: dict[str, Target], waiting: set[str], available: set[str],
                   resolve: Callable[[str, str], Resolution]) -> dict:
    """Discover candidates from the catalogue, then check versions and conflicts with rpmx."""
    possible, missing = bootstrap_candidates(targets, waiting, available)
    results = resolve_targets(possible, [arch], resolve)
    ready, failures = partition(possible, [arch], results)
    return {'arch': arch, 'candidates': possible, 'missing': missing, 'ready': ready,
            'unresolved': {name: by_arch[arch] for name, by_arch in failures.items()}}
