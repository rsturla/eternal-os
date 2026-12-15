"""Audit reachability without deleting objects or trusting a stale root list."""

from dataclasses import asdict
from hashlib import sha256
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from .test_candidate_release import candidate_fixture, SHA, TREE
else:
    from test_candidate_release import candidate_fixture, SHA, TREE

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.adapters import objects
    from eternal_build.adapters.storage import write
    from eternal_build.services import retention, shadow


class Retention(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = objects.Local(self.root / 'store')
        self.snapshot = self.root / 'roots.json'
        self.data = dict(schema='retention/v1', revision=1, running=[], checkpoints=[],
                         generations=[], archive=[], rollback=[])

    def put(self, content, stamp=1):
        path = self.root / 'payload'
        path.write_bytes(content)
        ref = objects.put(self.store, path, sha256(content).hexdigest())
        os.utime(self.store.root / ref.key, (stamp, stamp))
        return ref

    def audit(self):
        write(self.snapshot, self.data)
        return retention.audit(self.store, self.snapshot, now=100, grace=10)

    def test_shared_candidate_and_inflight_objects_are_counted_once(self):
        root = shadow.mirror(self.store, candidate_fixture(self.root), TREE, SHA)
        for group in ['archive', 'rollback', 'generations']:
            self.data[group].append(dict(kind='shadow/v1', **asdict(root)))
        active = self.put(b'active')
        self.data['running'].append(dict(kind='object', **asdict(active)))
        recent = self.put(b'recent', stamp=90)
        old = self.put(b'old', stamp=89)
        report = self.audit()
        live = {active, root, *shadow.inventory(self.store, root).values()}
        self.assertEqual(report.retained_objects, len(live))
        self.assertEqual(report.retained_bytes, sum(ref.size for ref in live))
        self.assertEqual(report.recent_bytes, recent.size)
        self.assertEqual(report.unreferenced_keys, [old.key])
        self.assertEqual(report.unreferenced_bytes, old.size)
        self.assertTrue((self.store.root / old.key).exists())

    def test_publication_race_requires_a_new_snapshot(self):
        active, next_root = self.put(b'active'), self.put(b'next')
        self.data['running'].append(dict(kind='object', **asdict(active)))
        original = objects.check

        def publish(stream, ref):
            original(stream, ref)
            self.data['revision'] += 1
            self.data['generations'].append(dict(kind='object', **asdict(next_root)))
            write(self.snapshot, self.data)

        with patch.object(objects, 'check', publish), self.assertRaisesRegex(ValueError, 'changed'):
            self.audit()
        self.assertEqual(self.audit().unreferenced_keys, [])

    def test_bad_roots_and_corrupt_objects_stop_the_audit(self):
        with self.assertRaisesRegex(ValueError, 'empty'):
            self.audit()
        ref = self.put(b'object')
        entry = dict(kind='future/v2', **asdict(ref))
        self.data['checkpoints'].append(entry)
        with self.assertRaisesRegex(ValueError, 'unknown'):
            self.audit()
        entry['kind'] = 'object'
        (self.store.root / ref.key).write_bytes(b'broken')
        with self.assertRaisesRegex(ValueError, 'corrupt'):
            self.audit()
        del self.data['archive']
        with self.assertRaisesRegex(ValueError, 'invalid'):
            self.audit()
