"""The optimized repair scheduler must preserve the original reachability rule."""

from itertools import permutations
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'scripts'), *sys.path]):
    from eternal_build.planner.cycles import ready_components


def reference(edges):
    reachable = {name: {name} | providers for name, providers in edges.items()}
    for via in edges:
        for providers in reachable.values():
            if via in providers:
                providers.update(reachable[via])
    return sorted(name for name, providers in reachable.items()
                  if all(name in reachable[provider] for provider in providers))


class ReadyComponents(unittest.TestCase):
    def test_every_directed_graph_of_four_recipes(self):
        pairs = list(permutations('abcd', 2))
        for bits in range(1 << len(pairs)):
            edges = {name: set() for name in 'abcd'}
            for bit, (consumer, provider) in enumerate(pairs):
                if bits & (1 << bit):
                    edges[consumer].add(provider)
            self.assertEqual(ready_components(edges), reference(edges), edges)

    def test_deep_chain_and_cycle_do_not_require_recursive_calls(self):
        edges = {str(i): {str(i + 1)} for i in range(4999)}
        edges['4999'] = set()
        self.assertEqual(ready_components(edges), ['4999'])
        edges['4999'].add('0')
        self.assertEqual(ready_components(edges), sorted(edges))
        edges['0'].add('outside')
        edges['outside'] = set()
        self.assertEqual(ready_components(edges), ['outside'])
        self.assertEqual(ready_components({}), [])
