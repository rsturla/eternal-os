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
    from eternal_build.domain.requests import NativeBatch, VerifyNative
    from eternal_build.services import native_batch as worker, native_verify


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
            lock = manifest.parent / 'inputs/x86_64.json'
            lock.parent.mkdir()
            lock.write_text(json.dumps({'inputs': {'root': {'packages': {'lib': [{'checksum': 'pinned'}]}}}}))
            target = {'inputs': worker.artifacts.digest(lock), 'locked': {}, 'consumed': []}
            manifest.write_text(json.dumps(dict(package=name, repository_id=worker.artifacts.digest(self.state),
                                                recipe_hash='recipe', build_release='1', view={},
                                                sources=[{'file': name + '.src.rpm'}], targets={'x86_64': target})))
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

    def test_verify_each_result_against_the_original_lock(self):
        batch = self.request()
        args = VerifyNative(package='a', state=batch.state, inputs=batch.inputs, output=batch.output,
                            batch=batch.batch, assignment=batch.assignment, expected=batch.expected, rpmx=batch.rpmx)
        result = args.output / 'a/x86_64'
        result.mkdir(parents=True)
        rpm = result / 'a.rpm'
        rpm.write_bytes(b'payload')
        source = self.items[0]['source']
        record = dict(schema=1, package='a', arch='x86_64', source_manifest=source, acceptance='pending',
                      consumed=[], locked={}, view={}, binaries={'a.rpm': worker.artifacts.digest(rpm)})
        manifest = result / 'source-manifest.json'
        reference = result / 'target.json'

        def submit():
            worker.write(manifest, record)
            worker.write(reference, {'schema': 'native-result/v1', 'batch': args.expected, 'name': 'a',
                                     'arch': 'x86_64', 'source': source, 'manifest': worker.artifacts.digest(manifest)})

        submit()
        receipt = dict(roots_complete=True, inputs=[{'root': 'build', 'checksum': 'pinned'}])
        with patch.object(native_verify.repository, 'capture') as capture:
            capture.side_effect = ['a\nx86_64\na.src.rpm', json.dumps(receipt)]
            self.assertEqual(native_verify.verify(args), dict(name='a', platform='x86_64', source=source,
                                                             receipt=worker.artifacts.digest(reference)))
            for header in ['a\naarch64\na.src.rpm', 'a\nx86_64\nb.src.rpm']:
                capture.side_effect = [header]
                with self.assertRaisesRegex(ValueError, 'architecture or source'):
                    native_verify.verify(args)
            capture.side_effect = ['unrelated\nx86_64\na.src.rpm', json.dumps(receipt)]
            with self.assertRaisesRegex(ValueError, 'planned outputs'):
                native_verify.verify(args)
            receipt['inputs'][0]['checksum'] = 'wrong'
            capture.side_effect = ['a\nx86_64\na.src.rpm', json.dumps(receipt)]
            with self.assertRaisesRegex(ValueError, 'locked build inputs'):
                native_verify.verify(args)
            rpm.write_bytes(b'altered')
            with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
                native_verify.verify(args)
            record['locked'] = {'unplanned': ['rpm']}
            submit()
            with self.assertRaisesRegex(ValueError, 'source inputs'):
                native_verify.verify(args)
            reference.write_text('{}')
            with self.assertRaisesRegex(ValueError, 'assigned batch'):
                native_verify.verify(args)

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
