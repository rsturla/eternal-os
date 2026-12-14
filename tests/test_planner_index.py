"""Exercise the full dependency index without RPM tools or timing thresholds."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'scripts'), *sys.path]):
    from eternal_build.planner import graph


class Inventory(list):
    """Repeated full scans must fail immediately even on a slow runner."""

    def __iter__(self):
        if getattr(self, 'scanned', False):
            raise AssertionError('second inventory scan in the same wave')
        self.scanned = True
        return super().__iter__()


class DistributionIndex(unittest.TestCase):
    def test_five_thousand_recipes_on_two_architectures(self):
        # Every recipe needs a common compiler and the previous recipe's header.
        # Only the middle provider changed, on one architecture. A second
        # consumer recorded an indirect dependency on it in its published lock.
        names = [f'pkg-{i}' for i in range(5000)]
        provider, direct, indirect = names[2500], names[2501], names[-1]
        arch = 'aarch64'
        baseline = {a: Inventory() for a in graph.ARCHES}
        catalog = {}
        for i, name in enumerate(names):
            requires = ['compiler', names[i - 1] + '-headers'] if i else []
            targets = {}
            for a, records in baseline.items():
                provides = [name + '-headers'] if i else ['compiler', name + '-headers']
                records.append(dict(name=name, source=name, provides=provides, requires=[]))
                targets[a] = dict(sources=[name], requires=[], build_requires=requires,
                                  outputs=[dict(name=name, provides=[name])], candidate_repository={'exclude': []})
            catalog[name] = dict(targets=targets)
        build = {'targets': {a: dict(rpms=[baseline[a][2500]], consumed=[], requires=[])
                             for a in graph.ARCHES}, 'view': {}}
        state = dict(catalog=catalog, arches=list(graph.ARCHES), baseline=baseline, policy={},
                     builds={provider: build}, interfaces={provider: {arch: 'new', 'x86_64': 'old'}},
                     baseline_interfaces={provider: dict.fromkeys(graph.ARCHES, 'old')},
                     published={'consumed': {indirect: {arch: [provider]}}})
        indexes = graph.dependency_indexes(state)
        self.assertEqual(graph.next_packages(state, indexes),
                         {name: [f'{provider} changed build inputs on {arch}'] for name in (direct, indirect)})
        self.assertEqual(graph.ready_packages(state, set(names), indexes), [names[0]])
        self.assertEqual(graph.ready_packages(state, {direct, indirect}, indexes), sorted([direct, indirect]))
        self.assertTrue(all(records.scanned for records in baseline.values()))
