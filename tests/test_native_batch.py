"""Exercise assignment fencing and atomic per-target publication without a builder."""

from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

if __package__:
    from .transaction_fixture import checkpoint
else:
    from transaction_fixture import checkpoint

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.domain import identity
    from eternal_build.domain.requests import NativeBatch
    from eternal_build.services import native_batch as worker


class NativeWorker(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / 'state.json'
        self.state.write_text(json.dumps(dict(checkpoint(pending=['a', 'b']), snapshot='d' * 64)))
        work = sha256(worker.encode(self.state, 'a' * 64)).hexdigest()
        assignment = identity.assign('a' * 64, work, int(time.time()) + 300, now=0)
        (self.root / 'assignment').write_bytes(identity.canonical(assignment))
        self.items = []
        self.data = dict(schema='native-batch/v1', assignment=identity.digest(assignment),
                         arch='x86_64', items=self.items)
        for name in ('a', 'b'):
            manifest = self.root / name / 'bundle/manifest.json'
            manifest.parent.mkdir(parents=True)
            manifest.write_text(json.dumps(dict(package=name, repository_id=worker.artifacts.digest(self.state),
                                                recipe_hash='recipe', build_release='1', view={}, targets={'x86_64': {}})))
            self.items.append(dict(name=name, source=worker.artifacts.digest(manifest)))
        self.enterContext(patch.object(worker.platform, 'machine', return_value='x86_64'))

    def request(self):
        batch = self.root / 'batch.json'
        batch.write_text(json.dumps(self.data))
        return NativeBatch(state=self.state, assignment=self.root / 'assignment', expected=worker.artifacts.digest(batch),
                           inputs=self.root, batch=batch, output=self.root / 'out', cache=self.root / 'cas', rpmx='rpmx')

    def test_rejects_modified_assignment_batch_checkpoint_and_foreign_targets(self):
        args = self.request()
        args.batch.write_bytes(args.batch.read_bytes() + b' ')
        with self.assertRaisesRegex(ValueError, 'digest'):
            worker.run(args)
        for change in [dict(arch='aarch64'), dict(assignment='c' * 64), dict(items=self.items * 2),
                       dict(items=[dict(name='other', source='f' * 64)])]:
            with self.subTest(change=change), patch.dict(self.data, change), self.assertRaises(ValueError):
                worker.run(self.request())
        self.state.write_bytes(self.state.read_bytes() + b' ')
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            worker.run(self.request())
        self.assertFalse(args.output.exists())

    def test_expiry_during_build_discards_the_target(self):
        args = self.request()
        expires = int(identity.read(args.assignment.read_bytes())['expires'])
        with patch.object(worker.time, 'time', return_value=expires - 1) as clock:
            def rebuild(request):
                output = request.output / 'a/x86_64'
                output.mkdir(parents=True)
                (output / 'source-manifest.json').write_text('{}')
                clock.return_value = expires

            with patch.object(worker.artifacts, 'rebuild', side_effect=rebuild), self.assertRaisesRegex(ValueError, 'expired'):
                worker.run(args)
        self.assertEqual(list(args.output.iterdir()), [])

    def test_modified_source_rejected_before_compilation(self):
        self.items[0]['source'] = 'c' * 64
        with patch.object(worker.artifacts, 'rebuild') as build, self.assertRaisesRegex(ValueError, 'digest'):
            worker.run(self.request())
        build.assert_not_called()

    def test_partial_result_never_visible(self):
        def rebuild(args):
            name = args.bundle.parent.name
            destination = args.output / name / args.arch
            destination.mkdir(parents=True)
            (destination / 'source-manifest.json').write_text('{}')
            if name == 'b':
                raise RuntimeError('interrupted')

        args = self.request()
        with patch.object(worker.artifacts, 'rebuild', side_effect=rebuild), self.assertRaisesRegex(RuntimeError, 'interrupted'):
            worker.run(args)
        self.assertEqual(list(args.output.iterdir()), [args.output / 'a'])
        receipt = json.loads((args.output / 'a/x86_64/target.json').read_bytes())
        self.assertEqual(receipt['batch'], args.expected)
        self.assertEqual(receipt['source'], self.items[0]['source'])
