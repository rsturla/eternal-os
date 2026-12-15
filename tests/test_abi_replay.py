"""Offline fault traces for the native release gate."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest

if __package__:
    from .abi_replay import EXPECTED, native_reports, replay
else:
    from abi_replay import EXPECTED, native_reports, replay


class ReleaseGate(unittest.TestCase):
    def setUp(self):
        self.base = dict(event='base', base='g0')
        results = {}
        for case, waves in EXPECTED.items():
            inventory = {}
            for name in [*EXPECTED['g0'], 'abi-a-devel']:
                version = case if name in waves or name == 'abi-a-devel' else 'g0'
                inventory[name] = 'sha256:' + hashlib.sha256(f'{name}-{version}'.encode()).hexdigest()
            results[case] = dict(waves=waves, build_count=len(waves), inventory=inventory,
                                 clean_install='passed')
        results['cascade']['restored_bytes'] = 1024
        self.x86 = dict(event='complete', base='g0', arch='x86_64', attempt=1,
                        results=results, expected=EXPECTED)
        self.arm = dict(self.x86, arch='aarch64')

    def test_invalid_traces(self):
        for events, reason in [
            ([self.x86], 'missing baseline'),
            ([self.base, dict(self.x86, event='unexpected')], 'unknown event'),
            ([self.base, self.x86, dict(self.x86, attempt=2)], 'conflicting results'),
            ([self.base, self.x86, self.arm, dict(event='queued', time_s=4),
              dict(event='merged', time_s=2)], 'invalid queue_s'),
        ]:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                replay(events)

    def test_worker_loss_late_result_and_duplicate_delivery(self):
        retry = dict(self.arm, attempt=2)
        events = [self.base, self.x86, dict(self.arm, event='lost'), self.arm]
        with self.assertRaisesRegex(ValueError, 'missing.*aarch64'):
            replay(events)
        self.assertEqual(replay(events + [retry, retry])['targets'], {'x86_64': self.x86, 'aarch64': retry})

    def test_base_advance_needs_two_fresh_results(self):
        events = [self.base, self.x86, dict(self.base, base='g1'), self.arm, dict(self.arm, base='g1')]
        with self.assertRaisesRegex(ValueError, 'missing.*x86_64'):
            replay(events)
        self.assertEqual(replay(events + [dict(self.x86, base='g1')])['targets']['aarch64']['base'], 'g1')

    def test_incompatible_consumer_or_missing_evidence_blocks_both(self):
        results = self.arm['results']
        cascade = results['cascade']

        def altered(**changes):
            return dict(self.arm, results=dict(results, cascade=dict(cascade, **changes)))

        for result, reason in [
            (dict(self.arm, event='blocked', reason='abi-b needs fixture_legacy'), 'abi-b needs'),
            (altered(restored_bytes=None), 'incomplete acceptance restore'),
            (altered(restored_bytes=True), 'incomplete acceptance restore'),
            (altered(restored_bytes=0), 'incomplete acceptance restore'),
            (altered(clean_install='failed'), 'incomplete'),
            (altered(waves={'abi-a': 0}), 'unexpected builds'),
            (altered(inventory={**cascade['inventory'], 'abi-app': None}), 'invalid RPM checksum'),
            (altered(inventory={}), 'unexpected RPM changes'),
            (dict(event='manual'), 'manual intervention'),
        ]:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                replay([self.base, self.x86, result])

    def test_native_reports_must_match_the_checkout_and_runner(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for event in [self.x86, self.arm]:
            path = root / ('abi-' + event['arch']) / 'abi-report.json'
            path.parent.mkdir()
            path.write_text(json.dumps(event))
        self.assertEqual(native_reports(root, 'g0')['interventions'], 0)
        with self.assertRaisesRegex(ValueError, 'unexpected native report'):
            native_reports(root, 'g1')
        path.write_text(json.dumps(dict(self.arm, expected={})))
        with self.assertRaisesRegex(ValueError, 'unexpected ABI plan'):
            native_reports(root, 'g0')
        path.unlink()
        with self.assertRaisesRegex(ValueError, 'missing native report for aarch64'):
            native_reports(root, 'g0')
        path.write_text(json.dumps(self.x86))
        with self.assertRaisesRegex(ValueError, 'unexpected native report'):
            native_reports(root, 'g0')

    def test_ambiguous_timestamps_are_rejected(self):
        dispatch = dict(event='dispatched', arch='x86_64', attempt=1, time_s=10)
        events = [self.base, self.x86, self.arm, dispatch]
        with self.assertRaisesRegex(ValueError, 'duplicate timestamp'):
            replay(events + [dict(dispatch, time_s=11)])
        for change in [dict(attempt=2), dict(arch='aarch64')]:
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'mixed streams'):
                replay(events + [dict(dispatch, event='started', time_s=14, **change)])

    def test_phase_times_exclude_other_phases(self):
        events = [self.base, self.x86, self.arm]
        self.assertIsNone(replay(events)['timings']['queue_s'])
        events.extend(dict(event=kind, time_s=stamp) for kind, stamp in [
            ('submitted', 10), ('dispatched', 12), ('started', 15), ('queued', 55), ('merged', 65), ('published', 85)])
        self.assertEqual(replay(events)['timings'], {
            'worker_wait_s': 3, 'pr_s': 45, 'queue_s': 10, 'publication_lag_s': 20})
