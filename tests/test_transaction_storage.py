"""Persist only coherent checkpoints, including under interrupted writes."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
import unittest

if __package__:
    from .transaction_fixture import checkpoint
else:
    from transaction_fixture import checkpoint
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'scripts'), *sys.path]):
    from eternal_build.adapters.storage import load_state, save_state, write
    from eternal_build.domain.state import InvalidState


class Checkpoints(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'state.json'
        self.state = checkpoint(wave=1, pending=['a'], completed={'a': 0})
        save_state(self.path, self.state)

    def test_inconsistent_states_never_replace_last_checkpoint(self):
        for changes in (dict(schema=True), dict(invalidated=['a']), dict(wave=False), dict(wave=-1), dict(wave_start=2),
                        dict(arches=['x86_64'] * 2), dict(arches=['other']), dict(reasons={}),
                        dict(pending=['a', 'a']), dict(pending=['b']), dict(catalog={'../a': {}}),
                        dict(repositories={'x86_64': 'digest'}), dict(interfaces={'a': None}),
                        dict(interfaces={'a': {'x86_64': 'two'}}), dict(builds={'a': {'wave': 1}}),
                        dict(builds={'a': {'wave': 0, 'targets': {}}})):
            with self.subTest(changes=changes), self.assertRaises(InvalidState):
                save_state(self.path, dict(self.state, **changes))
            self.assertEqual(load_state(self.path), self.state)

    def test_incomplete_dispatch_and_inventory_data_are_rejected(self):
        for key in ('catalog', 'published', 'baseline', 'policy', 'interfaces', 'requested'):
            state = dict(self.state)
            del state[key]
            with self.subTest(key=key), self.assertRaises(InvalidState):
                save_state(self.path, state)
        for key in ('consumed', 'rpms', 'fingerprint'):
            state = load_state(self.path)
            del state['builds']['a']['targets']['x86_64'][key]
            with self.subTest(key=key), self.assertRaises(InvalidState):
                save_state(self.path, state)
        with self.assertRaises(InvalidState):
            save_state(self.path, dict(self.state, catalog={'a': {}}))

    def test_consumed_candidate_must_be_recorded_in_build_history(self):
        build = self.state['builds']['a']
        build['view'] = self.state['interfaces']
        build['targets']['x86_64']['consumed'] = ['a']
        with self.assertRaisesRegex(InvalidState, 'missing candidate inputs'):
            save_state(self.path, self.state)
        build['candidate_inputs'] = ['a']
        save_state(self.path, self.state)

    def test_corrupt_documents_fail_before_dispatch(self):
        for data in ('null', '[1]', '{', '{"wave": 1, "wave": 2}'):
            self.path.write_text(data)
            with self.assertRaises(InvalidState):
                load_state(self.path)

    def test_interrupted_write_and_competing_writers(self):
        with patch('os.fsync', side_effect=OSError('disk full')), self.assertRaises(OSError):
            write(self.path, {'incomplete': True})
        self.assertEqual(load_state(self.path), self.state)
        states = [dict(self.state, build_release=i) for i in range(16)]
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda state: save_state(self.path, state), states))
        self.assertIn(load_state(self.path), states)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
