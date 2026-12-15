"""Exercise staging isolation, create-only writes and selective object reads."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import shutil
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
    from eternal_build.services import shadow


class Shadow(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.candidate = candidate_fixture(self.root)
        self.store = objects.Local(self.root / 'store')
        self.output = self.root / 'output'

    def mirror(self):
        return shadow.mirror(self.store, self.candidate, TREE, SHA)

    def test_concurrent_replay_without_actions_artifacts(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            roots = list(pool.map(lambda _: self.mirror(), range(3)))
        self.assertEqual(len(set(roots)), 1)
        original = (self.candidate / 'candidate.json').read_bytes()
        shutil.rmtree(self.candidate)
        shutil.rmtree(self.root / 'pool')
        shadow.restore(self.store, roots[0], self.output, TREE, SHA)
        self.assertEqual((self.output / 'candidate.json').read_bytes(), original)
        with self.assertRaises(FileExistsError):
            shadow.restore(self.store, roots[0], self.output, TREE, SHA)

    def test_read_only_selected_rpms(self):
        root = self.mirror()
        with patch.object(objects.Local, 'open', autospec=True, side_effect=objects.Local.open) as reads:
            size = shadow.binaries(self.store, root, 'probe', 'aarch64', self.output)
        self.assertEqual(size, len(b'aarch64'))
        self.assertEqual([call.args[1] for call in reads.call_args_list],
                         [root, objects.Object(sha256(b'aarch64').hexdigest(), size)])
        self.assertEqual([p.name for p in self.output.iterdir()], ['probe-1-1.aarch64.rpm'])

    def test_no_root_on_interruption(self):
        root = self.mirror()
        shutil.rmtree(self.store.root)
        create = objects.Local.create
        def interrupted(store, ref, stream):
            if ref.sha256 == sha256(b'x86_64').hexdigest():
                raise OSError('interrupted')
            create(store, ref, stream)
        with patch.object(objects.Local, 'create', interrupted), self.assertRaises(OSError):
            self.mirror()
        self.assertFalse((self.store.root / root.key).exists())
        self.assertEqual(self.mirror(), root)

    def test_corrupt_object_blocks_replay_and_restore(self):
        root = self.mirror()
        ref = objects.Object(sha256(b'x86_64').hexdigest(), 6)
        path = self.store.root / ref.key
        for payload in (b'short', b'broken', b'too long'):
            path.write_bytes(payload)
            with self.assertRaises(ValueError):
                self.mirror()
            with self.assertRaises(ValueError):
                shadow.restore(self.store, root, self.output, TREE, SHA)
            self.assertFalse(self.output.exists())
            self.assertEqual(path.read_bytes(), payload)
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            shadow.restore(self.store, root, self.output, TREE, SHA)
        self.assertEqual(self.mirror(), root)

    def test_unsafe_names_and_unexpected_tree(self):
        with self.assertRaises(ValueError):
            shadow.mirror(self.store, self.candidate, 'c' * 40, SHA)
        self.assertFalse(self.store.root.exists())
        for key in ('../outside', '/absolute', 'a//b', './name', '.'):
            path = self.root / 'manifest'
            ref = {'sha256': 'f' * 64, 'size': 1}
            path.write_text(json.dumps({'schema': 'shadow/v1', 'files': {'candidate.json': ref, key: ref}}))
            root = objects.put(self.store, path, sha256(path.read_bytes()).hexdigest())
            with self.assertRaisesRegex(ValueError, 'unsafe'):
                shadow.restore(self.store, root, self.output, TREE, SHA)

    def test_r2_conditional_write(self):
        try:
            import boto3
            from botocore.stub import ANY, Stubber
        except ImportError:
            self.skipTest('requires optional staging SDK')
        with patch.dict(os.environ, R2_STAGING_ACCESS_KEY_ID='test', R2_STAGING_SECRET_ACCESS_KEY='test',
                        R2_STAGING_SESSION_TOKEN='temporary'):
            with patch.object(boto3, 'client', wraps=boto3.client) as client:
                store = objects.R2('a' * 32, 'test-staging')
        self.assertEqual(client.call_args.kwargs['aws_session_token'], 'temporary')
        path = self.root / 'file'
        path.write_bytes(b'payload')
        ref = objects.Object(sha256(path.read_bytes()).hexdigest(), 7)
        key = dict(Bucket=store.bucket, Key=ref.key)
        put = dict(**key, IfNoneMatch='*', Body=ANY, ContentLength=7)
        with Stubber(store.client) as stub:
            stub.add_response('put_object', {}, put)
            stub.add_response('get_object', {'Body': io.BytesIO(b'payload')}, key)
            stub.add_client_error('put_object', 'PreconditionFailed', http_status_code=412, expected_params=put)
            stub.add_response('get_object', {'Body': io.BytesIO(b'corrupt')}, key)
            stub.add_client_error('put_object', 'AccessDenied', http_status_code=403, expected_params=put)
            self.assertEqual(objects.put(store, path, ref.sha256), ref)
            with self.assertRaisesRegex(ValueError, 'corrupt'):
                objects.put(store, path, ref.sha256)
            with self.assertRaises(store.client.exceptions.ClientError):
                objects.put(store, path, ref.sha256)
            stub.assert_no_pending_responses()
