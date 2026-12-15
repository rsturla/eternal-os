"""Read only a batch's source inputs and one sealed native repository."""

import os
from pathlib import Path
import shutil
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
    from eternal_build.adapters import objects
    from eternal_build.adapters.storage import read_json, write
    from eternal_build.services import acceptance_inputs as inputs
    from eternal_build.services.artifacts import digest


class AcceptanceInputs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = objects.Local(self.root / 'store')
        self.out = self.root / 'batch'
        self.state = self.root / 'state.json'
        self.repo = self.root / 'repository'
        self.pool = self.root / 'pool'
        arches = ['x86_64', 'aarch64']
        state = checkpoint(completed={'lib': 0, 'app': 1}, arches=arches, wave=2)
        state['repositories'] = {}
        for arch in arches:
            index = self.repo / arch / 'repodata/repomd.xml'
            index.parent.mkdir(parents=True)
            index.write_text(arch + ' metadata')
            state['repositories'][arch] = digest(index)
        for name, build in state['builds'].items():
            source = self.pool / f"source-w{build['wave']}-{name}"
            (source / 'src').mkdir(parents=True)
            srpm = source / 'src' / f'{name}.src.rpm'
            srpm.write_text(name + ' source')
            profile = source / 'test-profile.yaml'
            profile.write_text(name + ' profile')
            manifest = source / 'manifest.json'
            write(manifest, {'schema': 2, 'package': name, 'targets': dict.fromkeys(arches),
                             'sources': [{'file': srpm.name, 'sha256': digest(srpm)}],
                             'test_profile': digest(profile), 'rpmx': (ROOT / '.rpmx-revision').read_text().strip()})
            for arch in arches:
                binary = self.pool / f"binary-w{build['wave']}-{name}-{arch}" / name / arch
                rpm = self.repo / arch / f'{name}.rpm'
                rpm.write_text(name + ' ' + arch)
                build['targets'][arch]['rpms'][0]['sha256'] = digest(rpm)
                write(binary / 'source-manifest.json', {'package': name, 'arch': arch,
                      'source_manifest': digest(manifest), 'binaries': {rpm.name: digest(rpm)}})
        write(self.state, state)

    def stage(self):
        return inputs.stage(self.store, self.state, self.pool, self.repo, 'aarch64')

    def test_native_batch_reads_each_binary_once_and_only_the_selected_source(self):
        root = self.stage()
        index = read_json(self.store.root / root.key)
        expected = [root, objects.Object(**index['state'])]
        for subset in (index['repository'], index['subjects']['app']):
            expected.extend(objects.Object(**value) for value in subset.values())
        shutil.rmtree(self.repo)
        shutil.rmtree(self.pool)
        self.state.unlink()
        with patch.object(objects.Local, 'open', autospec=True, side_effect=objects.Local.open) as reads:
            size = inputs.materialize(self.store, root, 'aarch64', ['app'], self.out)
        self.assertCountEqual([call.args[1] for call in reads.call_args_list], expected)
        self.assertEqual(size, sum(ref.size for ref in expected))
        self.assertEqual((self.out / 'pool/binary-w1-app-aarch64/app/aarch64/app.rpm').read_text(), 'app aarch64')
        self.assertEqual((self.out / 'repository/aarch64/lib.rpm').read_text(), 'lib aarch64')
        self.assertFalse((self.out / 'repository/x86_64').exists())
        self.assertFalse((self.out / 'pool/source-w0-lib').exists())

    @unittest.skipUnless(os.environ.get('RUN_R2_STAGING') == '1', 'requires private staging access')
    def test_private_staging_round_trip(self):
        local = self.stage()
        remote = objects.R2(os.environ['CLOUDFLARE_ACCOUNT_ID'], os.environ['R2_STAGING_BUCKET'])
        root = inputs.stage(remote, self.state, self.pool, self.repo, 'aarch64')
        self.assertEqual(local, root)
        index = read_json(self.store.root / local.key)
        expected = [root, objects.Object(**index['state'])]
        for subset in (index['repository'], index['subjects']['app']):
            expected.extend(objects.Object(**item) for item in subset.values())
        with patch.object(remote, 'open', wraps=remote.open) as reads:
            size = inputs.materialize(remote, root, 'aarch64', ['app'], self.out)
        self.assertCountEqual([call.args[0] for call in reads.call_args_list], expected)
        self.assertEqual(size, sum(ref.size for ref in expected))
        self.assertEqual((self.out / 'repository/aarch64/app.rpm').read_bytes(), b'app aarch64')

    def test_shared_objects_are_fetched_once_and_writable_copies_are_independent(self):
        for name, wave in [('app', 1), ('lib', 0)]:
            source = self.pool / f'source-w{wave}-{name}'
            profile = source / 'test-profile.yaml'
            profile.write_text('shared profile')
            manifest = source / 'manifest.json'
            write(manifest, {**read_json(manifest), 'test_profile': digest(profile)})
            receipt = self.pool / f'binary-w{wave}-{name}-aarch64' / name / 'aarch64/source-manifest.json'
            write(receipt, {**read_json(receipt), 'source_manifest': digest(manifest)})
        root = self.stage()
        with patch.object(objects.Local, 'open', autospec=True, side_effect=objects.Local.open) as reads:
            size = inputs.materialize(self.store, root, 'aarch64', ['app', 'lib'], self.out)
        refs = [call.args[1] for call in reads.call_args_list]
        self.assertEqual(size, sum(ref.size for ref in set(refs)))
        self.assertEqual(len(refs), len(set(refs)))
        (self.out / 'pool/source-w1-app/test-profile.yaml').write_text('changed')
        self.assertEqual((self.out / 'pool/source-w0-lib/test-profile.yaml').read_text(), 'shared profile')

    def test_failed_validation_never_exposes_partial_inputs(self):
        root = self.stage()
        for arch, batch in [('x86_64', ['app']), ('aarch64', []), ('aarch64', ['app', 'app']), ('aarch64', ['other'])]:
            with self.assertRaises(ValueError):
                inputs.materialize(self.store, root, arch, batch, self.out)
        bad = self.store.root / 'shadow/v1/sha256' / digest(self.repo / 'aarch64/app.rpm')
        bad.write_bytes(b'broken')
        with self.assertRaises(ValueError):
            inputs.materialize(self.store, root, 'aarch64', ['app'], self.out)
        self.assertFalse(self.out.exists())

    def test_seal_and_source_receipts_are_required(self):
        index = self.repo / 'aarch64/repodata/repomd.xml'
        index.write_text('different')
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            self.stage()
        index.write_text('aarch64 metadata')
        write(self.pool / 'binary-w1-app-aarch64/app/aarch64/source-manifest.json', {})
        with self.assertRaisesRegex(ValueError, 'sealed build'):
            self.stage()

    def test_rejects_path_escape_in_object_index(self):
        root = self.stage()
        index = read_json(self.store.root / root.key)
        index['repository']['../escape.rpm'] = index['repository']['app.rpm']
        path = self.root / 'bad.json'
        write(path, index)
        bad = objects.put(self.store, path, digest(path))
        with self.assertRaisesRegex(ValueError, 'repository path'):
            inputs.materialize(self.store, bad, 'aarch64', ['app'], self.out)
        self.assertFalse(self.out.exists())
