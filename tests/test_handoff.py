"""Only the Python planner decides which sources can run in one wave."""

from pathlib import Path
import json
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
    from eternal_build.planner.handoff import encode


class Handoff(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'state.json'

    def export(self, state):
        self.path.write_text(json.dumps(state, sort_keys=True))
        return encode(self.path, 'a' * 64)

    def test_wave_excludes_blocked_and_unchanged_packages(self):
        state = checkpoint(pending=['lib', 'app', 'tool'], arches=('x86_64', 'aarch64'))
        state.update(snapshot='b' * 64, pending=['tool', 'lib'], blocked={'app': {'providers': ['lib']}})
        wire = self.export(state)
        self.assertEqual(json.loads(wire)['decision']['packages'], ['lib', 'tool'])
        self.assertEqual(wire, (ROOT / 'tests/fixtures/wave.json').read_bytes().rstrip(b'\n'))
        state['pending'] = ['lib']
        self.assertNotEqual(self.export(state), wire)

    def test_no_build_does_not_imply_acceptance(self):
        self.assertEqual(json.loads(self.export(checkpoint()))['decision'], {'action': 'empty'})
        state = checkpoint(completed={'lib': 0}, wave=1)
        self.assertEqual(json.loads(self.export(state))['decision'], {'action': 'seal'})
        state['repositories'] = {'x86_64': 'c' * 64}
        self.assertEqual(json.loads(self.export(state))['decision']['action'], 'accept')

    def test_incomplete_checkpoint_never_becomes_a_plan(self):
        with self.assertRaisesRegex(ValueError, 'snapshot'):
            self.export(checkpoint(pending=['lib']))
        with self.assertRaisesRegex(ValueError, 'unresolved'):
            self.export(dict(checkpoint(), blocked={'app': {}}))
