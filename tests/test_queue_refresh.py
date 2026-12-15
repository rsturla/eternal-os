"""Queue checkpoints retain only a verified closure on the new baseline."""

import copy
from dataclasses import replace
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
    from eternal_build.services import refresh, transaction


class QueueRefresh(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.old = checkpoint(completed={'app': 0}, wave=1, arches=('x86_64', 'aarch64'))
        self.now = checkpoint(pending=['app'], arches=('x86_64', 'aarch64'), commit='combined')
        self.now.update(tree='new', published={'hashes': {'other': 'new'}})
        self.path = self.root / 'previous.json'
        self.args = Initialise(state=self.root / 'current/state.json', cache=self.root, commit='combined',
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
        for arch in self.old['arches']:
            lock = refresh.readiness_lock(0, 'app', arch)
            self.assertEqual((self.args.state.parent / lock).read_bytes(), (self.root / lock).read_bytes())

    def test_dependency_change_discards_checkpoint_atomically(self):
        self.changed = 'new'
        initial = copy.deepcopy(self.now)
        self.assertFalse(self.run_refresh())
        self.assertEqual(self.now, initial)
        self.assertFalse((self.args.state.parent / 'readiness').exists())

    def test_preparation_keeps_independent_builds_and_schedules_changed_locks(self):
        arches = ('x86_64', 'aarch64')
        self.old = checkpoint(completed={'app': 0, 'other': 0}, wave=1, arches=arches)
        for name, build in self.old['builds'].items():
            for target in build['targets'].values():
                target['rpms'][0].update(source=name, provides=[name])
        self.now = checkpoint(pending=['app', 'other'], arches=arches, commit='combined')
        self.now.update(tree='new', published={'hashes': {'other': 'new'}})
        for arch in arches:
            self.write(self.root / 'readiness/wave-0/other' / arch, arch)
        self.record.side_effect = lambda directory, name, arch: {
            'view': {}, 'consumed': [], 'binaries': {name + '.rpm': 'a' * 64}}

        def probe(tool, recipe, arch, snapshot, cache, output, release):
            if recipe.parent.name == 'app' and arch == 'aarch64':
                return {'reason': 'changed dependency'}
            self.write(output, arch)

        self.resolve.side_effect = probe
        with patch.object(refresh.github, 'preparing', return_value=True):
            self.assertTrue(self.run_refresh())
        self.assertEqual(self.resolve.call_count, 4)
        self.assertEqual(self.now['invalidated'], ['app'])
        self.assertEqual(set(self.now['builds']), {'other'})
        self.assertEqual(set(self.now['interfaces']), {'other'})
        self.assertFalse((self.args.state.parent / 'readiness/wave-0/app').exists())
        self.assertEqual(self.now['reused_from']['packages'], ['other'])
        self.assertEqual(set(transaction.next_packages(self.now)), {'app'})

    def test_queue_rejects_legacy_checkpoint_even_on_unchanged_baseline(self):
        self.args = replace(self.args, queue_base='base')
        self.now['published'] = self.old['published']
        self.old['schema'] = 2
        with self.assertRaisesRegex(ValueError, 'incompatible transaction schema'):
            self.run_refresh()
        self.record.assert_not_called()
        self.assertFalse(self.now['builds'])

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


class QueueAdmission(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        recipes = checkpoint(pending=['app'])['catalog']
        for name, value in [('catalog', recipes), ('run', None), ('capture', 'tree'),
                            ('baseline_packages', []), ('emit', None)]:
            self.enterContext(patch.object(transaction, name, return_value=value))
        self.enterContext(patch.object(transaction.provenance, 'load', return_value=[]))
        self.enterContext(patch('yaml.safe_load', return_value={}))
        self.enterContext(patch.object(refresh, 'queue_baseline', return_value={'hashes': {}}))
        self.refresh = self.enterContext(patch.object(refresh, 'refresh', return_value=True))
        self.next = self.enterContext(patch.object(transaction, 'next_packages', return_value={}))
        self.wave = self.enterContext(patch.object(transaction, 'select_wave', return_value=[]))
        self.state = self.root / 'state.json'

    def initialise(self, *, previous=True, packages='["app"]'):
        transaction.initialise(Initialise(state=self.state, cache=self.root, commit='combined',
                               build_release=100, base_url='base', published='rolling', packages=packages,
                               arch='x86_64', queue_base='base', checkpoint=self.root / 'old' if previous else None))

    def test_missing_or_stale_checkpoint_cannot_start_a_build(self):
        with self.assertRaisesRegex(ValueError, 'no complete checkpoint'):
            self.initialise(previous=False)
        self.refresh.return_value = False
        with self.assertRaisesRegex(ValueError, 'checkpoint is stale'):
            self.initialise()
        self.wave.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_pr_falls_back_to_building_when_revalidation_fails(self):
        self.refresh.return_value = False
        self.wave.return_value = ['app']
        transaction.initialise(Initialise(state=self.state, cache=self.root, commit='combined',
                               build_release=100, base_url='base', published=None, packages='["app"]',
                               arch='x86_64', checkpoint=self.root / 'old'))
        state = json.loads(self.state.read_text())
        self.assertEqual(state['pending'], ['app'])
        self.assertEqual(state['builds'], {})
        self.assertNotIn('reused_from', state)

    def test_new_repairs_and_provider_changes_reject_the_group(self):
        self.next.return_value = {'app': ['new repair']}
        with self.assertRaisesRegex(ValueError, 'new builds.*app'):
            self.initialise()
        self.wave.assert_not_called()
        self.next.return_value = {}
        self.wave.return_value = ['app']
        with self.assertRaisesRegex(ValueError, 'provider changes.*app'):
            self.initialise()
        self.assertFalse(self.state.exists())

    def test_empty_selection_needs_no_checkpoint(self):
        self.initialise(previous=False, packages='[]')
        self.assertEqual(json.loads(self.state.read_text())['pending'], [])
        self.refresh.assert_not_called()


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
