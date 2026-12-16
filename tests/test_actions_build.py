"""Test the GitHub boundary without replacing the RPM execution engine."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import sys
import unittest

if __package__:
    from .transaction_fixture import checkpoint
else:
    from transaction_fixture import checkpoint
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.adapters import github as ACTIONS
    from eternal_build.planner import acceptance
SHA = 'a' * 40


class ArtifactTransport(unittest.TestCase):
    def archive(self, filename='state.json'):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as archive:
            archive.writestr(filename, '{"schema":1}')
        return stream.getvalue()

    def responses(self, archive, digest=None):
        return [{'artifacts': [{'id': 7, 'name': 'snapshot', 'expired': False,
                                'digest': digest or 'sha256:' + hashlib.sha256(archive).hexdigest()}]}, archive]

    def test_archive_corruption_is_rejected_before_extraction(self):
        archive = self.archive()
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / 'out'
            with patch.object(ACTIONS, 'api', side_effect=self.responses(archive, 'sha256:wrong')):
                with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
                    ACTIONS.download(123, 'snapshot', destination)
            self.assertFalse(destination.exists())

    def test_archive_cannot_write_outside_its_directory(self):
        archive = self.archive('../escaped')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(ACTIONS, 'api', side_effect=self.responses(archive)):
                with self.assertRaisesRegex(ValueError, 'unsafe artifact path'):
                    ACTIONS.download(123, 'snapshot', root / 'out')
            self.assertFalse((root / 'escaped').exists())

    def test_verified_snapshot_is_materialised(self):
        archive = self.archive()
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / 'out'
            with patch.object(ACTIONS, 'api', side_effect=self.responses(archive)):
                ACTIONS.download(123, 'snapshot', destination)
            self.assertEqual(json.loads((destination / 'state.json').read_text()), {'schema': 1})

    def test_multiple_artifacts_from_a_run_share_one_listing(self):
        archive = self.archive()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            indexes = {}
            with patch.object(ACTIONS, 'api', side_effect=[self.responses(archive)[0], archive, archive]) as api:
                ACTIONS.download(123, 'snapshot', root / 'first', indexes)
                ACTIONS.download(123, 'snapshot', root / 'second', indexes)
            listings = [call for call in api.call_args_list if '/artifacts?' in call.args[0]]
            self.assertEqual(len(listings), 1)


class WaveTransport(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF_NAME="topic"))

    def snapshot(self, root):
        transaction = root / 'transaction'
        transaction.mkdir()
        state = checkpoint(commit=SHA, wave=4, pending=['c'], completed={'a': 0, 'b': 3},
                           arches=('x86_64', 'aarch64'))
        context = {'source_sha': SHA, 'source_ref': 'topic', 'root_run': 9, 'pr_number': 85,
                   'runs': {'0': 10, '3': 13}}
        (transaction / 'state.json').write_text(json.dumps(state))
        ACTIONS.save(transaction, context)
        return transaction

    def test_only_sealed_rpms_are_linked_into_the_test_repository(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        transaction = self.snapshot(root)
        state, context = ACTIONS.read(transaction)
        args = argparse.Namespace(transaction=transaction, arch='x86_64', packages=['a'])
        target = transaction / 'tests/repository/x86_64/a.rpm'
        target.parent.mkdir(parents=True)
        source = transaction / 'tests/pool/binary-w0-a-x86_64/a/x86_64'
        source.mkdir(parents=True)
        binary = source / 'a.rpm'
        binary.write_bytes(b'candidate')
        digest = hashlib.sha256(binary.read_bytes()).hexdigest()
        (source / 'source-manifest.json').write_text(json.dumps(
            dict(package='a', arch=args.arch, binaries={'a.rpm': digest})))
        with (patch.object(ACTIONS, 'read', return_value=(state, context)),
              patch.object(acceptance, 'candidates', return_value=['a']),
              patch.object(ACTIONS, 'download')):
            with self.assertRaisesRegex(ValueError, 'differ from the sealed transaction'):
                ACTIONS.test_inputs(args)
            self.assertFalse(target.exists())
            state['builds']['a']['targets'][args.arch]['rpms'][0]['sha256'] = digest
            ACTIONS.test_inputs(args)
            self.assertTrue(target.samefile(binary))

    def test_summary_carries_prior_runs_and_rebuild_decisions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state, context = ACTIONS.read(self.snapshot(root))
            state['reused_from'] = dict(commit=SHA, tree='tree', packages=['a'])
            state['closure_history'] = {'key': dict(wave=3, packages={'b': {'reasons': ['provider a changed']}})}
            state['reasons']['c'] = ['missing <symbol> from b']
            summary = root / 'summary'
            with patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(summary), GITHUB_REPOSITORY='owner/repo',
                            GITHUB_SERVER_URL='https://example.org'):
                ACTIONS.transaction_summary(state, context)
            for text in ('Reused: a', 'provider a changed', 'Build · c: missing &lt;symbol&gt; from b',
                         'actions/runs/9)', 'actions/runs/10)', 'actions/runs/13)'):
                self.assertIn(text, summary.read_text())

    def test_initialisation_keeps_pr_identity_in_transport_context(self):
        with tempfile.TemporaryDirectory() as temporary:
            transaction = self.snapshot(Path(temporary))
            with patch.dict(os.environ, GITHUB_RUN_ID='9'), patch.object(ACTIONS, 'status') as status, patch.object(ACTIONS, 'describe'):
                ACTIONS.initialise(argparse.Namespace(transaction=transaction, ref='topic', pr_number=85))
            state, context = ACTIONS.read(transaction)
            status.assert_not_called()
            self.assertEqual(context['pr_number'], 85)
            self.assertNotIn('pr_number', state)

    def test_final_source_bundles_come_from_their_latest_build_runs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            transaction = self.snapshot(root)
            args = argparse.Namespace(transaction=transaction, artifacts=root / 'candidates')
            with patch.object(ACTIONS, 'download') as download:
                ACTIONS.sources(args)
            self.assertEqual([(call.args[0], call.args[1]) for call in download.call_args_list], [
                (10, 'source-w0-a'), (13, 'source-w3-b')])
            self.assertNotIn('runs', json.loads((transaction / 'state.json').read_text()))

    def test_acceptance_batches_cover_each_package_once_on_each_architecture(self):
        with tempfile.TemporaryDirectory() as temporary:
            transaction = self.snapshot(Path(temporary))
            path = transaction / 'state.json'
            state = json.loads(path.read_text())
            state = checkpoint(commit=SHA, wave=4, arches=state['arches'],
                               completed={f'p{index}': 0 for index in range(119)})
            path.write_text(json.dumps(state))
            with patch.object(ACTIONS.subprocess, 'check_output', return_value=SHA), patch.object(ACTIONS, 'outputs') as outputs:
                ACTIONS.describe(argparse.Namespace(transaction=transaction))
            matrix = outputs.call_args.args[0]['matrix']['include']
            self.assertEqual(len(matrix), 60)
            self.assertTrue(all(0 < len(cell['packages']) <= 4 for cell in matrix))
            for arch in state['arches']:
                packages = [package for cell in matrix if cell['arch'] == arch for package in cell['packages']]
                self.assertEqual(sorted(packages), sorted(state['builds']))

    def test_only_outstanding_acceptance_reaches_the_matrix(self):
        state = checkpoint(commit=SHA, wave=1, arches=('x86_64', 'aarch64'), completed={'probe': 0})
        context = dict(source_sha=SHA, accepted={'x86_64': ['probe']})
        with patch.object(ACTIONS, 'read', return_value=(state, context)), \
                patch.object(ACTIONS.subprocess, 'check_output', return_value=SHA), patch.object(ACTIONS, 'outputs') as outputs:
            ACTIONS.describe(argparse.Namespace(transaction=None), summarize=False)
            jobs = outputs.call_args.args[0]
            self.assertTrue(jobs['needs_tests'])
            self.assertEqual([cell['arch'] for cell in jobs['matrix']['include']], ['aarch64'])
            context['accepted']['aarch64'] = ['probe']
            ACTIONS.describe(argparse.Namespace(transaction=None), summarize=False)
            self.assertFalse(outputs.call_args.args[0]['needs_tests'])

    def test_acceptance_must_come_from_successful_ci_on_the_same_branch_and_policy(self):
        run = dict(id=14, head_sha=SHA, event='workflow_dispatch', conclusion='success', head_branch='topic',
                   path='.github/workflows/ci.yml', repository=dict(full_name='owner/repo'))
        snapshot = dict(id=13, head_sha=SHA)
        with patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo'), \
                patch.object(ACTIONS.subprocess, 'check_output', return_value=b'') as diff:
            self.assertEqual(ACTIONS.acceptance_run([run], snapshot, 'topic'), 14)
            for change in (dict(head_sha='other'), dict(head_branch='other'), dict(conclusion='failure'),
                           dict(id=12), dict(event='pull_request'), dict(path='other')):
                self.assertIsNone(ACTIONS.acceptance_run([dict(run, **change)], snapshot, 'topic'))
            diff.return_value = b'.github/workflows/_accept-rpm.yml'
            self.assertIsNone(ACTIONS.acceptance_run([run], snapshot, 'topic'))

    def test_expired_or_unrelated_acceptance_cannot_skip_tests(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            transaction = self.snapshot(root)
            _, context = ACTIONS.read(transaction)
            ACTIONS.save(transaction, dict(context, acceptance_run=[14, 13]))
            args = argparse.Namespace(transaction=transaction, artifacts=root / 'candidates')
            for expired in (True, False):
                with patch.object(ACTIONS, 'api', return_value={'artifacts': [dict(expired=expired)]}), \
                        patch.object(ACTIONS, 'download'), patch.object(ACTIONS, 'read_json', wraps=ACTIONS.read_json) as read:
                    read.side_effect = lambda path: {'inputs': 99} if path.name == 'candidate.json' else json.loads(path.read_bytes())
                    ACTIONS.sources(args)
                self.assertNotIn('accepted', ACTIONS.read(transaction)[1])

    @patch.dict(os.environ, GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_RUN_ID='14')
    def test_background_preparation_can_dispatch_a_build(self):
        with tempfile.TemporaryDirectory() as temporary:
            transaction = self.snapshot(Path(temporary))
            _, context = ACTIONS.read(transaction)
            ref = 'ci/rebuild/85/base/source/head'
            ACTIONS.save(transaction, dict(context, source_ref=ref))
            with (patch.object(ACTIONS.subprocess, 'check_output', return_value=SHA + ' refs/heads/' + ref),
                  patch.object(ACTIONS, 'api', return_value={'workflow_run_id': 15, 'html_url': 'url'}) as api):
                ACTIONS.dispatch(argparse.Namespace(transaction=transaction))
                self.assertEqual(api.call_args_list[0].args[1]['inputs']['phase'], 'build')

    def test_empty_transaction_reports_success_without_dispatch(self):
        state = {'commit': SHA, 'pending': [], 'builds': {}}
        with patch.object(ACTIONS, 'read', return_value=(state, {})), patch.object(ACTIONS, 'status') as status:
            ACTIONS.dispatch(argparse.Namespace(transaction=None))
        status.assert_called_once_with(SHA, 'success', 'No RPM changes')

    @patch.dict(os.environ, GITHUB_EVENT_NAME='workflow_dispatch')
    def test_queue_can_only_dispatch_acceptance(self):
        with tempfile.TemporaryDirectory() as temporary:
            transaction = self.snapshot(Path(temporary))
            args = argparse.Namespace(transaction=transaction)
            state, context = ACTIONS.read(transaction)
            with patch.object(ACTIONS, 'api') as api:
                with patch.dict(os.environ, GITHUB_EVENT_NAME='merge_group'):
                    with self.assertRaisesRegex(ValueError, 'cannot dispatch builds'):
                        ACTIONS.dispatch(args)
                context['source_ref'] = 'gh-readonly-queue/main/pr-85-' + 'b' * 40
                ACTIONS.save(transaction, context)
                with self.assertRaisesRegex(ValueError, 'cannot dispatch builds'):
                    ACTIONS.dispatch(args)
                api.assert_not_called()
            state['pending'] = []
            state['reasons'] = {}
            (transaction / 'state.json').write_text(json.dumps(state))
            with (patch.dict(os.environ, GITHUB_EVENT_NAME='merge_group', GITHUB_RUN_ID='14'),
                  patch.object(ACTIONS.subprocess, 'check_output', return_value=SHA + ' refs/heads/' + context['source_ref']),
                  patch.object(ACTIONS, 'api', return_value={'workflow_run_id': 15, 'html_url': 'url'}) as api):
                ACTIONS.dispatch(args)
                self.assertEqual(api.call_args_list[0].args[1]['inputs']['phase'], 'accept')

    @patch.dict(os.environ, GITHUB_EVENT_NAME='pull_request')
    def test_branch_movement_cannot_dispatch_a_different_checkout(self):
        with tempfile.TemporaryDirectory() as temporary:
            transaction = self.snapshot(Path(temporary))
            with patch.object(ACTIONS.subprocess, 'check_output', return_value='b' * 40 + '\trefs/heads/topic\n'), patch.object(ACTIONS, 'api') as api:
                with self.assertRaisesRegex(ValueError, 'source ref moved'):
                    ACTIONS.dispatch(argparse.Namespace(transaction=transaction))
            api.assert_not_called()

    @patch.dict(os.environ, GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_REF='refs/heads/build-infrastructure')
    def test_staging_sends_only_the_next_step_to_the_coordinator(self):
        with tempfile.TemporaryDirectory() as temporary:
            transaction = self.snapshot(Path(temporary))
            _, context = ACTIONS.read(transaction)
            ACTIONS.save(transaction, dict(context, staging=True))
            with (patch.object(ACTIONS.subprocess, 'check_output', return_value=SHA + ' refs/heads/build-infrastructure'),
                  patch.object(ACTIONS, 'staging_dispatch', return_value={'workflow_run_id': 15, 'html_url': 'url'}) as send,
                  patch.object(ACTIONS, 'status'), patch.object(ACTIONS, 'api') as api):
                ACTIONS.dispatch(argparse.Namespace(transaction=transaction))
                send.assert_called_once_with(9, 'build', 4)
                api.assert_not_called()

    @patch.dict(os.environ, GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_REF='refs/heads/build-infrastructure')
    def test_dispatch_uses_the_saved_ref_and_snapshot_generation(self):
        with tempfile.TemporaryDirectory() as temporary:
            transaction = self.snapshot(Path(temporary))
            with patch.dict(os.environ, GITHUB_RUN_ID='14'), patch.object(ACTIONS.subprocess, 'check_output', return_value=SHA + '\trefs/heads/topic\n'), patch.object(ACTIONS, 'api', return_value={'workflow_run_id': 15, 'html_url': 'https://example.invalid/15'}) as api:
                ACTIONS.dispatch(argparse.Namespace(transaction=transaction))
            self.assertEqual(api.call_args_list[0].args[1], {'ref': 'topic', 'inputs': {
                'phase': 'build', 'snapshot_run': '14', 'wave': '4', 'source_sha': SHA, 'pr_number': '85'}})
            status = api.call_args_list[1].args[1]
            self.assertEqual(status['state'], 'pending')
            self.assertEqual(status['target_url'], 'https://example.invalid/15')




class SnapshotReuse(unittest.TestCase):
    def args(self, root):
        return argparse.Namespace(run=13, previous_sha=None, ref='refs/heads/topic', pr_number=85,
                                  output=root / 'previous', artifacts=root / 'artifacts')

    def api(self, path, **kwargs):
        if path == 'actions/runs/13':
            return {'id': 13, 'status': 'completed', 'conclusion': 'success', 'head_sha': SHA, 'path': '.github/workflows/ci.yml'}
        return {'artifacts': [{'name': 'transaction-w4', 'expired': False},
                              {'name': 'candidate-pool', 'expired': False}]}

    def download(self, run, name, destination, indexes):
        destination.mkdir(parents=True)
        if name.startswith('transaction-w'):
            state = checkpoint(commit=SHA, wave=4, completed={'done': 3})
            (destination / 'state.json').write_text(json.dumps(state))
            ACTIONS.save(destination, {'source_sha': SHA, 'source_ref': 'topic', 'pr_number': 85,
                                       'runs': {'3': 13}})

    def test_background_restore_across_bases_binds_head_and_forces_lock_checks(self):
        from eternal_build.services import integration
        head = 'b' * 40
        old_ref = f'ci/rebuild/85/base/{SHA}/{head}'
        ref = f'ci/rebuild/85/new-base/current/{head}'
        previous = dict(tree='tree', source=SHA, ref=old_ref)
        attempt = dict(ref=ref, source='current', head=head, tree='new-tree', previous=previous)
        run = dict(self.api('actions/runs/13'), head_branch=old_ref, event='workflow_dispatch',
                   repository={'full_name': 'owner/repo'})

        def api(path):
            if path.startswith('actions/runs?'):
                self.assertIn('head_sha=' + SHA, path)
                return {'workflow_runs': [run]}
            return self.api(path)

        def download(run, name, destination, indexes):
            self.download(run, name, destination, indexes)
            if name.startswith('transaction-w'):
                _, context = ACTIONS.read(destination)
                ACTIONS.save(destination, dict(context, source_ref=old_ref))

        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict(os.environ, GITHUB_REF_NAME=ref, INTEGRATION_URL='test', GITHUB_SHA='current',
                         GITHUB_REPOSITORY='owner/repo'),
              patch.object(integration, 'read', return_value=dict(state=dict(attempts={'85': attempt}))),
              patch.object(integration, 'git', return_value='new-tree'),
              patch.object(ACTIONS, 'api', side_effect=api),
              patch.object(ACTIONS, 'download', side_effect=download),
              patch.object(ACTIONS.subprocess, 'run'),
              patch.object(ACTIONS.subprocess, 'check_output', return_value=b''),
              patch.object(ACTIONS, 'outputs') as outputs):
            args = self.args(Path(tmp))
            args.run = None
            previous['ref'] = old_ref + 'other'
            with self.assertRaisesRegex(ValueError, 'another PR or head'):
                ACTIONS.restore(args)
            previous['ref'] = old_ref
            previous['tree'] = attempt['tree']
            with self.assertRaisesRegex(ValueError, 'checkpoint tree differs'):
                ACTIONS.restore(args)
            previous['tree'] = 'tree'
            ACTIONS.restore(args)
            outputs.assert_called_once_with({'restored': True, 'revalidate': True})

    def test_explicit_snapshot_verifies_pr_identity_and_restores_transport(self):
        with tempfile.TemporaryDirectory() as temporary:
            args = self.args(Path(temporary))
            with patch.object(ACTIONS, 'api', side_effect=self.api), \
                 patch.object(ACTIONS, 'download', side_effect=self.download) as download, \
                 patch.object(ACTIONS.subprocess, 'run') as fetch, patch.object(ACTIONS, 'outputs') as outputs:
                ACTIONS.restore(args)
            self.assertEqual([c.args[1] for c in download.call_args_list], ['transaction-w4', 'candidate-pool'])
            self.assertEqual(ACTIONS.read(args.output)[1]['runs'], {'3': 13})
            self.assertIn(SHA, fetch.call_args.args[0])
            outputs.assert_called_once_with({'restored': True})

    def test_cancelled_run_can_only_restore_its_own_completed_wave(self):
        for owner in (13, 12):
            with self.subTest(owner=owner), tempfile.TemporaryDirectory() as tmp:
                args = self.args(Path(tmp))

                def api(path):
                    data = self.api(path)
                    return dict(data, conclusion='cancelled') if path == 'actions/runs/13' else data

                def download(run, name, destination, indexes):
                    self.download(run, name, destination, indexes)
                    if name.startswith('transaction-w'):
                        state, context = ACTIONS.read(destination)
                        state = checkpoint(commit=SHA, wave=4, pending=['next'], completed={'done': 3})
                        (destination / 'state.json').write_text(json.dumps(state))
                        ACTIONS.save(destination, dict(context, runs={'3': owner}))

                with patch.object(ACTIONS, 'api', side_effect=api), patch.object(ACTIONS, 'download', side_effect=download), \
                     patch.object(ACTIONS.subprocess, 'run'), patch.object(ACTIONS, 'outputs'):
                    if owner == 13:
                        ACTIONS.restore(args)
                        self.assertEqual(ACTIONS.read(args.output)[0]['pending'], ['next'])
                    else:
                        with self.assertRaisesRegex(ValueError, 'foreign wave'):
                            ACTIONS.restore(args)
                        self.assertFalse(args.output.exists())

    def test_automatic_restore_skips_incompatible_fingerprints(self):
        with tempfile.TemporaryDirectory() as temporary:
            args = self.args(Path(temporary))
            args.run, args.previous_sha = None, SHA
            def api(path, **kwargs):
                if path.startswith('actions/runs?'):
                    return {'workflow_runs': [self.api('actions/runs/13')]}
                return self.api(path, **kwargs)
            def old_snapshot(run, name, destination, indexes):
                self.download(run, name, destination, indexes)
                (destination / 'state.json').write_text(json.dumps({'schema': 1, 'commit': SHA, 'pending': []}))
            with patch.object(ACTIONS, 'api', side_effect=api), \
                    patch.object(ACTIONS, 'download', side_effect=old_snapshot), patch.object(ACTIONS, 'outputs') as outputs:
                ACTIONS.restore(args)
            outputs.assert_called_once_with({'restored': False})
            self.assertFalse(args.output.exists())

    def test_another_pr_snapshot_cannot_supply_candidate_artifacts(self):
        with tempfile.TemporaryDirectory() as temporary:
            args = self.args(Path(temporary))
            args.pr_number = 99
            with patch.object(ACTIONS, 'api', side_effect=self.api), \
                 patch.object(ACTIONS, 'download', side_effect=self.download) as download:
                with self.assertRaisesRegex(ValueError, 'another source or pull request'):
                    ACTIONS.restore(args)
            self.assertEqual(download.call_count, 1)
            self.assertFalse(args.output.exists())

    def test_pr_update_discovers_the_previous_commit_without_a_fixed_run_id(self):
        with tempfile.TemporaryDirectory() as temporary:
            args = self.args(Path(temporary))
            args.run, args.previous_sha = None, SHA
            def api(path, **kwargs):
                if path.startswith('actions/runs?'):
                    return {'workflow_runs': [self.api('actions/runs/13')]}
                return self.api(path, **kwargs)
            with patch.object(ACTIONS, 'api', side_effect=api), \
                 patch.object(ACTIONS, 'download', side_effect=self.download), \
                 patch.object(ACTIONS.subprocess, 'run'), patch.object(ACTIONS.subprocess, 'check_output', return_value=b''), \
                 patch.object(ACTIONS, 'outputs') as outputs:
                ACTIONS.restore(args)
            outputs.assert_called_once_with({'restored': True})

    def test_new_rolling_generation_only_revalidates_a_complete_build_of_this_pr(self):
        for case in ('complete', 'cancelled', 'different-pr', 'different-head'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                args = self.args(Path(tmp))
                args.run, args.previous_sha, args.base, args.published = None, SHA, 'origin/main', 'https://repo/rolling'
                if case == 'different-pr':
                    args.pr_number = 86
                if case == 'different-head':
                    args.previous_sha = 'b' * 40

                def api(path):
                    if path.endswith('/pulls'):
                        return []
                    if path.startswith('actions/runs?'):
                        run = self.api('actions/runs/13')
                        if case == 'cancelled':
                            run['conclusion'] = 'cancelled'
                        return {'workflow_runs': [run]}
                    return self.api(path)

                with (patch.object(ACTIONS, 'api', side_effect=api),
                      patch.object(ACTIONS, 'download', side_effect=self.download) as download,
                      patch.object(ACTIONS.subprocess, 'run'),
                      patch.object(ACTIONS.subprocess, 'check_output', return_value=''),
                      patch('eternal_build.adapters.repository.read_remote', return_value={'hashes': {'other': 'new'}}),
                      patch.object(ACTIONS, 'outputs') as outputs):
                    ACTIONS.restore(args)
                if case == 'complete':
                    outputs.assert_called_once_with({'restored': True, 'revalidate': True})
                    self.assertTrue(args.artifacts.exists())
                else:
                    outputs.assert_called_once_with({'restored': False})
                    self.assertEqual(download.call_count, 1)

    def test_changed_checkpoint_inputs_start_fresh_before_pool_download(self):
        with tempfile.TemporaryDirectory() as temporary:
            args = self.args(Path(temporary))
            args.run, args.previous_sha = None, SHA
            def api(path, **kwargs):
                if path.startswith('actions/runs?'):
                    return {'workflow_runs': [self.api('actions/runs/13')]}
                return self.api(path, **kwargs)
            with (patch.object(ACTIONS, 'api', side_effect=api),
                  patch.object(ACTIONS, 'download', side_effect=self.download) as download,
                  patch.object(ACTIONS.subprocess, 'run'),
                  patch.object(ACTIONS.subprocess, 'check_output', return_value=b'.rpmx-revision'),
                  patch.object(ACTIONS, 'outputs') as outputs):
                ACTIONS.restore(args)
            outputs.assert_called_once_with({'restored': False})
            self.assertEqual(download.call_count, 1)
            self.assertFalse(args.output.exists())

    def test_new_pr_can_reuse_the_exact_merged_main_tree(self):
        with tempfile.TemporaryDirectory() as temporary:
            args = self.args(Path(temporary))
            args.run, args.previous_sha, args.base, args.pr_number = None, None, 'origin/main', 99

            def api(path, **kwargs):
                if path.endswith('/pulls'):
                    return [{'head': {'sha': SHA}}]
                if path.startswith('actions/workflows/ci.yml/runs?'):
                    return {'workflow_runs': [self.api('actions/runs/13')]}
                return self.api(path, **kwargs)

            def download(run, name, destination, indexes):
                self.download(run, name, destination, indexes)
                if name.startswith('transaction-w'):
                    path = destination / 'state.json'
                    state = json.loads(path.read_text())
                    state['tree'] = 'c' * 40
                    path.write_text(json.dumps(state))

            with patch.object(ACTIONS, 'api', side_effect=api), \
                    patch.object(ACTIONS, 'download', side_effect=download), \
                    patch.object(ACTIONS.subprocess, 'check_output', side_effect=['c' * 40, 'c' * 40, b'']), \
                    patch.object(ACTIONS.subprocess, 'run'), patch.object(ACTIONS, 'outputs') as outputs:
                ACTIONS.restore(args)
            outputs.assert_called_once_with({'restored': True})

    def test_restore_rejects_malformed_sha_before_querying_runs(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(ACTIONS, 'api') as api:
            args = self.args(Path(temporary))
            args.run = None
            for queue in (False, True):
                for sha in (SHA[:7], 'z' * 40, SHA + '&page=2'):
                    with self.subTest(queue=queue, sha=sha):
                        args.queue, args.previous_sha = queue, sha
                        with self.assertRaisesRegex(ValueError, 'invalid previous commit SHA'):
                            ACTIONS.restore(args)
            api.assert_not_called()

    def test_queue_restores_only_binaries_from_a_settled_resume(self):
        with tempfile.TemporaryDirectory() as temporary:
            args = self.args(Path(temporary))
            args.queue, args.run, args.previous_sha = True, None, SHA
            run = dict(self.api('actions/runs/13'), repository={'full_name': 'owner/repo'})

            def api(path, **kwargs):
                if path.startswith('actions/workflows/ci.yml/runs?'):
                    return {'workflow_runs': [run]}
                return {'artifacts': [{'name': name, 'expired': False}
                                      for name in ('transaction-w4', 'acceptance-inputs')]}

            def download(run, name, destination, indexes):
                self.download(run, name, destination, indexes)
                if name == 'acceptance-inputs':
                    for directory in ('pool/binary-w3-done-x86_64', 'pool/source-w3-done', 'repository'):
                        (destination / directory).mkdir(parents=True)

            with (patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo'),
                  patch.object(ACTIONS, 'api', side_effect=api), patch.object(ACTIONS, 'download', side_effect=download),
                  patch.object(ACTIONS.subprocess, 'run'), patch.object(ACTIONS.subprocess, 'check_output', return_value=b''),
                  patch.object(ACTIONS, 'outputs') as outputs):
                ACTIONS.restore(args)
                outputs.assert_called_once_with({'restored': True})
            self.assertEqual([p.name for p in args.artifacts.iterdir()], ['binary-w3-done-x86_64'])

    def test_queue_checkpoint_is_scoped_to_the_original_pr(self):
        with tempfile.TemporaryDirectory() as temporary:
            args = self.args(Path(temporary))
            args.queue, args.run, args.previous_sha = True, None, SHA
            run = dict(self.api('actions/runs/13'), repository={'full_name': 'owner/repo'})

            def api(path, **kwargs):
                if path.startswith('actions/workflows/ci.yml/runs?'):
                    return {'workflow_runs': [run]}
                return self.api(path, **kwargs)

            with patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo'), \
                    patch.object(ACTIONS, 'api', side_effect=api), \
                    patch.object(ACTIONS, 'download', side_effect=self.download), \
                    patch.object(ACTIONS.subprocess, 'run'), patch.object(ACTIONS.subprocess, 'check_output', return_value=b''), \
                    patch.object(ACTIONS, 'outputs') as outputs:
                args.pr_number = 86
                ACTIONS.restore(args)
                outputs.assert_called_once_with({'restored': False})
                args.pr_number = 85
                ACTIONS.restore(args)
                outputs.assert_called_with({'restored': True})


class CandidateSelection(unittest.TestCase):
    def test_string_outputs_are_literal_and_collections_remain_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'outputs'
            with patch.dict(os.environ, GITHUB_OUTPUT=str(output)):
                ACTIONS.outputs({'source_sha': SHA, 'packages': ['a'], 'skip': False})
            self.assertEqual(output.read_text(), f'source_sha={SHA}\npackages=["a"]\nskip=false\n')

    def args(self):
        return argparse.Namespace(commit='b' * 40, run=13, pr_number=None)

    def api(self, path, body=None):
        if path == 'actions/runs/13':
            return {'id': 13, 'path': '.github/workflows/ci.yml', 'repository': {'full_name': 'owner/repo'},
                    'status': 'completed', 'conclusion': 'success', 'head_sha': SHA}
        if path.endswith('/pulls'):
            return [{'head': {'sha': SHA}}]
        if path.startswith('actions/workflows/ci.yml/runs?'):
            return {'workflow_runs': [self.api('actions/runs/13')] if SHA in path else []}
        if path.startswith('actions/runs/13/artifacts?'):
            return {'artifacts': [{'name': 'release-candidate', 'expired': False}]}
        if path.startswith('commits/'):
            return {'commit': {'tree': {'sha': 'c' * 40}}}
        raise AssertionError(path)

    def test_successful_candidate_survives_rebase_with_the_same_tree(self):
        with patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo'), \
                patch.object(ACTIONS, 'api', side_effect=self.api), patch.object(ACTIONS, 'outputs') as outputs:
            ACTIONS.candidate(self.args())
        outputs.assert_called_once_with({'run': 13, 'source_sha': SHA, 'skip': False})

    def test_merged_pr_discovers_its_original_head_artifacts(self):
        args = self.args()
        args.run = None
        with patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo'), \
                patch.object(ACTIONS, 'api', side_effect=self.api), patch.object(ACTIONS, 'outputs') as outputs:
            ACTIONS.candidate(args)
        outputs.assert_called_once_with({'run': 13, 'source_sha': SHA, 'skip': False})

    def test_queue_marker_is_only_a_locator_for_the_exact_verified_tree(self):
        args = self.args()
        args.run, args.include_queue = None, True
        tree = 'c' * 40

        def api(path):
            if path.startswith('actions/artifacts?'):
                return {'artifacts': [{'id': 3, 'expired': False, 'name': f'queued-tree-{tree}',
                                       'workflow_run': {'id': 12}}]}
            if path.endswith('/status'):
                return {'statuses': []}
            if path == 'actions/runs/12':
                return dict(self.api('actions/runs/13'), event='merge_group')
            if path.endswith('/pulls'):
                return []
            if path == f'commits/{SHA}':
                return {'commit': {'tree': {'sha': actual}}}
            return self.api(path)

        with patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo'), \
                patch.object(ACTIONS, 'api', side_effect=api), patch.object(ACTIONS, 'outputs') as outputs:
            actual = 'd' * 40
            with self.assertRaisesRegex(ValueError, 'no accepted candidate'):
                ACTIONS.candidate(args)
            actual = tree
            ACTIONS.candidate(args)
            outputs.assert_called_once_with({'run': 13, 'source_sha': SHA, 'skip': False})

    def test_empty_transaction_skips_publication_after_rebase(self):
        args = self.args()
        args.run = None

        def api(path):
            if '/artifacts?' in path:
                return {'artifacts': []}
            if path == f'commits/{SHA}/status':
                return {'statuses': [{'context': 'RPM transaction', 'state': 'success',
                                      'description': 'No RPM changes'}]}
            return self.api(path)

        with patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo'), \
                patch.object(ACTIONS, 'api', side_effect=api), patch.object(ACTIONS, 'outputs') as outputs:
            ACTIONS.candidate(args)
        outputs.assert_called_once_with({'skip': True})

    def test_expired_wrong_tree_failed_and_other_workflow_runs_cannot_release(self):
        for error in ('expired', 'tree', 'failed', 'workflow', 'repository'):
            def api(path, body=None):
                result = self.api(path, body)
                if error == 'expired' and '/artifacts?' in path:
                    result['artifacts'][0]['expired'] = True
                if error == 'tree' and path == f'commits/{SHA}':
                    result['commit']['tree']['sha'] = 'd' * 40
                if path == 'actions/runs/13':
                    if error == 'failed': result['conclusion'] = 'failure'
                    if error == 'workflow': result['path'] = '.github/workflows/other.yml'
                    if error == 'repository': result['repository']['full_name'] = 'fork/repo'
                return result
            with self.subTest(error=error), patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo'), \
                    patch.object(ACTIONS, 'api', side_effect=api), patch.object(ACTIONS, 'outputs') as outputs:
                with self.assertRaisesRegex(ValueError, 'no accepted candidate'):
                    ACTIONS.candidate(self.args())
                outputs.assert_not_called()

    def test_reviewed_fork_sha_cannot_move_before_import(self):
        pull = {'state': 'open', 'base': {'repo': {'full_name': 'owner/repo'}}, 'head': {'sha': SHA}}
        with patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo'), patch.object(ACTIONS, 'api', return_value=pull) as api:
            with self.assertRaisesRegex(ValueError, 'moved since review'):
                ACTIONS.import_pr(argparse.Namespace(number=42, sha='b' * 40))
        self.assertEqual(api.call_count, 1)


class SourceCache(unittest.TestCase):
    def cache(self, sources):
        with tempfile.TemporaryDirectory() as directory:
            recipe = Path(directory) / 'recipe'
            output = Path(directory) / 'out'
            recipe.write_text(json.dumps({'sources': sources}))
            with patch.dict(os.environ, GITHUB_OUTPUT=str(output)):
                ACTIONS.source_cache(argparse.Namespace(recipe=recipe))
            return output.read_text().splitlines()

    def test_only_exact_source_objects_are_cached(self):
        git = {'kind': 'git', 'digest': 'sha512:' + 'a' * 128}
        archive = {'kind': 'archive', 'digest': 'sha256:' + 'b' * 64}
        lines = self.cache([git, archive, git])
        self.assertEqual(lines, self.cache([git, dict(archive, digest=archive["digest"].upper())]))
        self.assertEqual(lines, self.cache([archive, git]))
        self.assertEqual(lines[1:], ['paths<<END_SOURCES', '~/.cache/rpmx/cas/sha256/' + 'b' * 64,
                                     '~/.cache/rpmx/cas/sha512/' + 'a' * 128, 'END_SOURCES'])
        self.assertNotEqual(lines[0], self.cache([git])[0])
        self.assertEqual(self.cache([]), ['key='])

    def test_invalid_source_cannot_add_cache_paths(self):
        for digest in ('../file', 'sha512:' + 'b' * 128 + '\nEND_SOURCES\nkey=other'):
            with self.assertRaisesRegex(ValueError, 'source cache digest'):
                self.cache([{'kind': 'archive', 'digest': digest}])


if __name__ == '__main__':
    unittest.main()
