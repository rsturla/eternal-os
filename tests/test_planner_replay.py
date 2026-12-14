"""Replay recorded decisions with the real planner and no repositories or builders."""

import argparse
from copy import deepcopy
import importlib.util
from itertools import product
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests/fixtures/planner'
SPEC = importlib.util.spec_from_file_location('transaction', ROOT / 'scripts/build-transaction.py')
TX = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(TX)


def replay(state, waiting, results):
    """Use recorded resolver outcomes. Reject unexpected or repeated probes."""
    remaining = dict(results)

    def resolve(rpmx, recipe, arch, repository, cache, output, release):
        name = recipe.parent.name
        evidence = args.state.parent / 'readiness' / f'wave-{state["wave"]}' / name / arch
        snapshot = view.call_args.args[0].output.resolve().as_uri()
        expected = (TX.RPMX, ROOT / 'packages' / name / 'package.yaml', snapshot, args.cache,
                    evidence, state['build_release'] + state['wave'])
        actual = (rpmx, recipe, repository, cache, output, release)
        if actual != expected:
            raise AssertionError(f'{name}/{arch} resolver arguments: {actual!r} != {expected!r}')
        return remaining.pop((name, arch))

    with tempfile.TemporaryDirectory() as temporary, patch.object(TX, 'view') as view, \
            patch.object(TX.recipe_inputs, 'resolve', side_effect=resolve), patch('sys.stderr'):
        args = argparse.Namespace(state=Path(temporary) / 'state.json', cache=Path(temporary) / 'cache')
        ready = TX.select_wave(state, args, waiting)
        view.assert_called_once()
    if remaining:
        raise AssertionError(f'unused resolution evidence: {sorted(remaining)}')
    return ready


class ProductionReplay(unittest.TestCase):
    def setUp(self):
        self.data = yaml.safe_load((FIXTURES / 'production.yaml').read_text())
        self.arches = self.data['arches']
        self.state = dict(arches=self.arches, policy=self.data['policy'], wave=0,
                          build_release=self.data['build_release'],
                          catalog={}, baseline={arch: [] for arch in self.arches}, builds={})
        for name, recipe in self.data['recipes'].items():
            target = dict(build_requires=self.data['common'] + recipe['requires'], sources=[name],
                          outputs=[dict(name=name, provides=recipe['provides'])], candidate_repository={'exclude': []})
            self.state['catalog'][name] = {'targets': {arch: deepcopy(target) for arch in self.arches}}

    def test_first_wave_before_and_after_resolution_first_scheduling(self):
        waiting = set(self.state['catalog'])
        # #95 gated the first wave with the ordering rule still used for repairs.
        self.assertEqual(TX.ready_packages(self.state, waiting), self.data['ordered'])
        # #96 successfully resolved every requested recipe on each architecture.
        self.assertEqual(len(waiting), 119)
        self.assertEqual(len(self.data['ordered']), 56)
        passed = dict.fromkeys(product(waiting, self.arches), None)  # No resolver diagnostic.
        self.assertEqual(replay(self.state, waiting, passed), sorted(waiting))
        self.assertEqual(self.state['blocked'], {})

    def test_late_dnf5_change_rebuilds_eternal_base_once(self):
        repair = self.data['repair']
        state = self.state
        state['catalog'] = {name: state['catalog'][name] for name in ('dnf5', 'eternal-base')}
        for name, entry in state['catalog'].items():
            for target in entry['targets'].values():
                target.update(requires=['dnf5'] if name == 'eternal-base' else [],
                              outputs=[dict(name=name, provides=[name])])
        state.update(wave=repair['wave'], wave_start=0, build_release=repair['build_release'],
                     baseline_interfaces={'dnf5': repair['baseline']}, interfaces={'dnf5': repair['current']})
        consumer = state['builds']['eternal-base'] = {
            'view': {}, 'targets': {arch: dict(consumed=[], requires=[], rpms=[]) for arch in self.arches}}
        reasons = TX.next_packages(state)
        self.assertEqual(reasons, {'eternal-base': repair['reasons']})
        passed = dict.fromkeys(product(reasons, self.arches), None)
        self.assertEqual(replay(state, set(reasons), passed), ['eternal-base'])
        self.assertEqual(state['blocked'], {})
        consumer['view'] = {'dnf5': repair['current']}
        self.assertEqual(TX.next_packages(state), {})
