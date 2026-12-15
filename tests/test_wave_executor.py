"""The coordinator must reject failed or incomplete execution adapters."""

from unittest.mock import Mock, patch
import json
from pathlib import Path
import tempfile
import sys
import unittest

if __package__:
    from .transaction_fixture import checkpoint
else:
    from transaction_fixture import checkpoint

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.services import execution as WAVES


class WaveExecutor(unittest.TestCase):
    def test_direct_execution_uses_one_tool_for_all_phases(self):
        args = WAVES.Execute(state=Path('state'), artifacts=Path('pool'), output=Path('out'),
                             cache=Path('cache'), rpmx='/pinned/rpmx', previous_candidate=Path('accepted'))
        with patch.object(WAVES, 'load_state', side_effect=[{'pending': ['p'], 'reused_from': {'commit': 'old'}}, {'pending': []}]), \
                patch.object(WAVES, 'LocalExecutor') as worker, patch.object(WAVES.transaction, 'advance') as advance, \
                patch.object(WAVES.transaction, 'seal') as seal, patch.object(WAVES.publication, 'pack'):
            WAVES.build(args)
        worker.assert_called_once_with(args.artifacts, args.cache, args.rpmx, args.previous_candidate)
        self.assertEqual(advance.call_args.args[0].rpmx, args.rpmx)
        self.assertEqual(seal.call_args.args[0].rpmx, args.rpmx)

    def test_invalid_previous_candidate_stops_before_build(self):
        args = WAVES.Execute(state=Path('state'), artifacts=Path('pool'), output=Path('out'),
                             cache=Path('cache'), rpmx='unused', previous_candidate=Path('accepted'))
        executor = Mock(spec=WAVES.Executor)
        with patch.object(WAVES, 'load_state', return_value={'pending': ['p']}), self.assertRaisesRegex(ValueError, 'resume'):
            WAVES.build(args, executor)
        executor.build_wave.assert_not_called()

    def test_empty_transaction_does_not_build_accept_or_export(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / 'state.json'
            state.write_text(json.dumps(checkpoint()))
            args = WAVES.Execute(state=state, artifacts=root / 'artifacts', output=root / 'candidate',
                                      cache=root / 'cache', rpmx='unused', max_waves=8)
            WAVES.build(args, executor=Mock(spec=WAVES.Executor))
            self.assertEqual(set(root.iterdir()), {state})

    def test_failed_or_incomplete_adapter_cannot_advance_or_accept(self):
        for failure in (True, False):
            with self.subTest(worker_failure=failure), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                state = root / 'state.json'
                state.write_text(json.dumps(checkpoint(pending=['provider'])))
                original = state.read_bytes()
                calls = []

                class Executor:
                    def build_wave(self, state_path):
                        calls.append(('build', state_path.read_bytes()))
                        if failure:
                            raise RuntimeError('worker failed')
                        # A worker returning without its RPM artifacts must
                        # fail validation just as a failed worker does.

                    def accept(self, state_path, repository):
                        calls.append(('accept', state_path.read_bytes()))

                args = WAVES.Execute(state=state, artifacts=root / 'artifacts', output=root / 'candidate',
                                          cache=root / 'cache', rpmx='unused', max_waves=8)
                with self.assertRaises(RuntimeError if failure else FileNotFoundError):
                    WAVES.build(args, executor=Executor())
                self.assertEqual(calls, [('build', original)])
                self.assertEqual(state.read_bytes(), original)
                self.assertFalse(args.output.exists())


if __name__ == '__main__':
    unittest.main()
