"""Retirement plans are offline reports, never authorization to delete packages."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from .transaction_fixture import checkpoint
else:
    from transaction_fixture import checkpoint

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.planner.retirements import analyze


def rpm(name, *, source=None, provides=(), requires=()):
    return dict(name=name, source=source or name, provides=[name, *provides], requires=list(requires))


class RetirementPlan(unittest.TestCase):
    def setUp(self):
        self.state = checkpoint(arches=('x86_64', 'aarch64'))
        self.family = {'successor': None, 'binaries': {}}
        self.intent = {'schema': 'retirements/v1', 'families': {'old': self.family}}
        for arch in self.state['arches']:
            self.family['binaries'][arch] = ['old']
            self.state['baseline'][arch] = [
                rpm('old', provides=['api']), rpm('client', requires=['api', 'helper']),
                rpm('helper', requires=['client']), rpm('eternal-base', requires=['client']),
                rpm('unrelated')]

    def plan(self):
        return analyze(self.state, self.intent, ['eternal-base'])['targets']

    def test_leaf_and_transitive_runtime_cycle(self):
        self.assertEqual(self.plan()['aarch64']['unresolved'], {'client': ['api']})
        self.assertEqual(self.plan()['aarch64']['affected'], ['client', 'eternal-base', 'helper', 'old'])
        self.assertEqual(self.plan()['aarch64']['affected_roots'], ['eternal-base'])
        self.intent['families'] = {'unrelated': self.family}
        self.family['binaries'] = {arch: ['unrelated'] for arch in self.state['arches']}
        for target in self.plan().values():
            self.assertEqual(target['affected'], ['unrelated'])
            self.assertFalse(target['unresolved'])
            self.assertFalse(target['affected_roots'])

    def test_replacement_must_exist_on_each_architecture(self):
        self.family['successor'] = 'new'
        self.state['baseline']['x86_64'].append(rpm('new', provides=['api']))
        with self.assertRaisesRegex(ValueError, 'missing successor new.*aarch64'):
            self.plan()
        self.state['baseline']['aarch64'].append(rpm('new'))
        with self.assertRaisesRegex(ValueError, 'unrelated successor'):
            self.plan()
        self.state['baseline']['aarch64'][-1]['provides'].append('api')
        for target in self.plan().values():
            self.assertFalse(target['unresolved'])
            self.assertEqual(target['lost_capabilities'], ['old'])

    def test_output_loss_inferred_from_verified_target_inventory(self):
        state = checkpoint(completed={'lib': 0}, wave=1)
        state['baseline']['x86_64'] = [rpm('lib'), rpm('lib-devel', source='lib'),
                                       rpm('client', requires=['lib-devel'])]
        state['builds']['lib']['targets']['x86_64']['rpms'][0].update(rpm('lib'))
        state['catalog']['client'] = deepcopy(state['catalog']['lib'])
        state['published'].update(consumed={'client': {'x86_64': ['lib']}},
                                  locked={'client': {'x86_64': {'lib': ['lib-devel']}}})
        result = analyze(state, {'schema': 'retirements/v1', 'families': {}}, ['client'])['targets']['x86_64']
        self.assertEqual(result['removed'], [{'source': 'lib', 'binary': 'lib-devel'}])
        self.assertEqual(result['locked_consumers'], {'client': ['lib-devel']})
        self.assertEqual(result['unresolved'], {'client': ['lib-devel']})

    def test_cross_architecture_replacement_reports_a_missing_family(self):
        state = checkpoint(completed={'streams': 0}, wave=1, arches=('x86_64', 'aarch64'))
        for arch, source in [('aarch64', 'new'), ('x86_64', 'old')]:
            state['baseline'][arch] = [rpm('old')]
            state['builds']['streams']['targets'][arch]['rpms'][0].update(rpm(source))
        result = analyze(state, {'schema': 'retirements/v1', 'families': {}}, ['old'])['targets']
        self.assertEqual(result['aarch64']['absent_families'], ['old'])
        self.assertEqual(result['aarch64']['missing_roots'], ['old'])
        self.assertFalse(result['x86_64']['removed'])
        with self.assertRaisesRegex(ValueError, 'recreates retired source'):
            analyze(state, self.intent, ['old'])

    def test_stale_inventory_and_self_authorization_are_rejected(self):
        self.family['approved'] = True
        with self.assertRaisesRegex(ValueError, 'invalid retirement family'):
            self.plan()
        del self.family['approved']
        self.family['binaries']['x86_64'] = []
        with self.assertRaisesRegex(ValueError, 'inventory mismatch'):
            self.plan()

    def test_cli_replays_identically_and_preserves_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, intent = Path(tmp) / 'state', Path(tmp) / 'intent'
            state.write_text(json.dumps(self.state))
            intent.write_text(json.dumps(self.intent))
            before = state.read_bytes(), intent.read_bytes()
            command = [sys.executable, ROOT / 'scripts/eternal-build', 'retirement-plan',
                       '--state', state, '--intent', intent]
            for _ in range(2):
                self.assertEqual(json.loads(subprocess.check_output(command, cwd=tmp))['targets'], self.plan())
            self.assertEqual(before, (state.read_bytes(), intent.read_bytes()))
