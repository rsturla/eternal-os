"""Transfer only the pinned dependency payloads selected by a native job."""

from hashlib import sha256, sha512
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.services import native_inputs as inputs
    from eternal_build.adapters.signed_reads import SignedReads


class NativeInputs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.cache = root / 'fresh'
        self.store = inputs.objects.Local(root / 'store')
        self.keys = []
        for algorithm, data in [(sha256, b'rpm'), (sha512, b'rpm'), (sha256, b'other')]:
            key = algorithm().name + ':' + algorithm(data).hexdigest()
            path = inputs.location(root / 'original', key)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            self.keys.append(key)
        self.refs = inputs.stage(self.store, root / 'original', self.keys)

    def test_only_one_download_for_overlapping_locks_and_hash_aliases(self):
        a, b, other = self.keys
        with patch.object(inputs.objects, 'fetch', wraps=inputs.objects.fetch) as fetch:
            self.assertEqual(inputs.restore(self.store, self.refs, [a, b, a], self.cache), 3)
            self.assertEqual(inputs.restore(self.store, self.refs, [b, a], self.cache), 0)
            fetch.assert_called_once()
        self.assertFalse(inputs.location(self.cache, other).exists())
        inputs.location(self.cache, a).write_bytes(b'poison')
        with self.assertRaisesRegex(ValueError, 'corrupt'):
            inputs.restore(self.store, self.refs, [a], self.cache)

    def test_replay_disk_index_and_reject_symlinks(self):
        a, b, _ = self.keys
        pool = self.cache.parent / 'pool'
        inputs.pack(pool, self.cache.parent / 'original', self.keys)
        self.assertEqual(inputs.unpack(pool, self.cache, {a, b}), 3)
        self.assertEqual(inputs.unpack(pool, self.cache, {a, b}), 0)
        path = inputs.location(self.cache, a)
        path.unlink()
        path.symlink_to(self.cache.parent / 'outside')
        with self.assertRaisesRegex(ValueError, 'cache link'):
            inputs.unpack(pool, self.cache, {a})
        self.assertFalse((self.cache.parent / 'outside').exists())

    @unittest.skipUnless(os.environ.get('RUN_R2_STAGING') == '1', 'requires private staging access')
    def test_private_staging_round_trip(self):
        account = os.environ['CLOUDFLARE_ACCOUNT_ID']
        remote = inputs.objects.R2(account, os.environ['R2_STAGING_BUCKET'])
        refs = inputs.stage(remote, self.cache.parent / 'original', self.keys)
        self.assertEqual(refs, self.refs)
        a, b, other = self.keys
        ref = refs[a]
        reader = SignedReads(account, remote.bucket, {ref.key: remote.download_url(ref)})
        self.assertEqual(inputs.restore(reader, refs, [a, b], self.cache), 3)
        with self.assertRaisesRegex(PermissionError, 'unassigned'):
            inputs.restore(reader, refs, [other], self.cache)

    def test_transport_digest_cannot_override_the_lock(self):
        key, _, other = self.keys
        with self.assertRaisesRegex(ValueError, 'missing'):
            inputs.restore(self.store, {}, [key], self.cache)
        with self.assertRaisesRegex(ValueError, 'corrupt'):
            inputs.restore(self.store, {key: self.refs[other]}, [key], self.cache)
        self.assertFalse(inputs.location(self.cache, key).exists())

    def test_lock_is_pinned_and_paths_are_restricted(self):
        path = self.cache.parent / 'inputs.json'
        path.write_text(json.dumps({'payloads': self.keys}))
        expected = inputs.digest(path)
        self.assertEqual(inputs.locked(path, expected), set(self.keys))
        path.write_text(json.dumps({'payloads': ['sha256:../x']}))
        with self.assertRaisesRegex(ValueError, 'digest'):
            inputs.locked(path, expected)
        with self.assertRaisesRegex(ValueError, 'invalid locked'):
            inputs.locked(path, inputs.digest(path))
