"""Queue checkpoints retain only a verified closure on the new baseline."""

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from .transaction_fixture import checkpoint
else:
    from transaction_fixture import checkpoint

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'scripts'), *sys.path]):
    from eternal_build.domain.requests import Initialise
    from eternal_build.services import refresh


class QueueRefresh(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.old = checkpoint(completed={'app': 0}, wave=1, arches=('x86_64', 'aarch64'))
        self.now = checkpoint(pending=['app'], arches=('x86_64', 'aarch64'), commit='combined')
        self.now.update(tree='new', published={'hashes': {'other': 'new'}})
        self.path = self.root / 'previous.json'
        self.args = Initialise(state=self.root / 'state', cache=self.root, commit='combined',
                               build_release=100, base_url='', published='', packages='changed', arch='all')
        self.changed = None
        for arch in self.old['arches']:
            self.write(self.root / 'readiness/wave-0/app' / arch, arch)
        self.git = self.enterContext(patch.object(refresh, 'git', side_effect=[b'tree', b'']))
        self.enterContext(patch.object(refresh.repository, 'frozen_view', return_value=self.root))
        self.record = self.enterContext(patch.object(refresh.repository, 'checked_binaries', return_value={
            'view': {}, 'consumed': [], 'binaries': {'app.rpm': 'a' * 64}}))
        self.resolve = self.enterContext(patch.object(refresh.rpmx, 'resolve', side_effect=self.probe))

    def write(self, directory, arch):
        inputs = directory / 'inputs'
        inputs.mkdir(parents=True)
        lock = {'document': 'rpmx-build-inputs', 'version': 1, 'target': arch, 'recipe': 'app',
                'inputs': {'root': {'repositories': [], 'packages': [{'checksum': self.changed or 'old'}]}}}
        (inputs / f'{arch}.json').write_text(json.dumps(lock))

    def probe(self, tool, recipe, arch, snapshot, cache, output, release):
        self.write(output, arch)

    def run_refresh(self):
        self.path.write_text(json.dumps(self.old))
        return refresh.refresh(self.root, self.now, self.args, self.path)

    def test_unrelated_release_preserves_current_metadata_and_rechecks_both_architectures(self):
        self.assertTrue(self.run_refresh())
        self.assertEqual(self.resolve.call_count, 2)
        self.assertEqual(self.now['published']['hashes'], {'other': 'new'})
        self.assertEqual(self.now['commit'], 'combined')
        self.assertEqual(set(self.now['baseline_interfaces']['app']), {'x86_64', 'aarch64'})
        self.assertEqual(self.now['reused_from']['packages'], ['app'])
        self.assertEqual(self.now['wave_start'], 1)

    def test_dependency_change_discards_checkpoint_atomically(self):
        self.changed = 'new'
        initial = copy.deepcopy(self.now)
        self.assertFalse(self.run_refresh())
        self.assertEqual(self.now, initial)

    def test_docs_only_skips_resolution(self):
        self.now['published'] = self.old['published']
        self.assertTrue(self.run_refresh())
        self.resolve.assert_not_called()

    def test_worker_change_prevents_reuse(self):
        self.git.side_effect = [b'tree', b'profiles/native.profile.yaml']
        self.assertFalse(self.run_refresh())
        self.record.assert_not_called()

    def test_different_recipe_never_restores(self):
        self.now['catalog']['app']['hash'] = 'changed'
        self.assertFalse(self.run_refresh())

    def test_missing_lock_is_not_evidence(self):
        (self.root / 'readiness/wave-0/app/aarch64/inputs/aarch64.json').unlink()
        self.assertFalse(self.run_refresh())

    def test_wrong_manifest_is_fatal(self):
        self.record.return_value['binaries'] = {}
        with self.assertRaisesRegex(ValueError, 'checkpoint evidence'):
            self.run_refresh()


class QueueBaseline(unittest.TestCase):
    def test_wait_for_package_publication_but_not_documentation(self):
        previous = {'commit': 'old'}
        released = {'commit': 'published'}
        with patch.object(refresh.repository, 'read_remote', side_effect=[previous, released]), \
                patch.object(refresh.generation, 'authenticate') as verify, \
                patch.object(refresh, 'git', side_effect=[b'', b'packages/a/files/source', b'', b'packages/a/README.md']), \
                patch.object(refresh.time, 'sleep') as sleep:
            result = refresh.queue_baseline(Path.cwd(), 'https://repo/rolling', 'base')
        self.assertEqual(result, released)
        self.assertEqual(verify.call_count, 2)
        sleep.assert_called_once_with(30)

    def test_stalled_previous_release_fails_closed(self):
        with patch.object(refresh.repository, 'read_remote', return_value={'commit': 'old'}), \
                patch.object(refresh.generation, 'authenticate'), \
                patch.object(refresh, 'git', return_value=b'.rpmx-revision'), \
                patch.object(refresh.time, 'sleep'), patch('builtins.print'):
            with self.assertRaisesRegex(ValueError, 'publication is behind'):
                refresh.queue_baseline(Path.cwd(), 'https://repo/rolling', 'base')
