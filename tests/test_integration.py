"""Queue races with real git trees and simulated GitHub events."""

from contextlib import chdir
import copy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'scripts'), *sys.path]):
    from eternal_build.adapters import github
    from eternal_build.services import integration, production, publisher, queue
    from eternal_build.services.integration import git


class Integration(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        git('init', '-q', '-b', 'main')
        git('config', 'user.name', 'Test')
        git('config', 'user.email', 'test@example.org')
        git('config', 'commit.gpgsign', 'false')
        self.base = self.commit('README.md')
        self.pin = dict(commit=self.base, tree=self.tree(), manifest='initial', indexes={})
        self.state = integration.seed(self.pin, self.pin, self.base)

    def commit(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(path)
        git('add', path)
        git('commit', '-qm', 'test')
        return git('rev-parse', 'HEAD')

    def test_replay_keeps_reviewed_branch_and_rebuilds_on_a_new_main(self):
        git('checkout', '-qb', 'feature')
        first = self.commit('packages/a/a')
        head = self.commit('packages/b/b')
        git('checkout', '-q', 'main')
        self.assertEqual(queue.replay('7', self.base, head, self.tree()), [])
        for path in ('docs/new.md', 'packages/c/c'):
            base = self.commit(path)
            tree = git('merge-tree', '--write-tree', base, head)
            chain = queue.replay('7', base, head, tree)
            self.assertEqual(len(chain), 2)
            self.assertEqual(git('rev-parse', 'feature'), head)
            self.assertEqual(git('rev-parse', 'main'), base)
            self.assertEqual(git('rev-parse', chain[0] + '^'), base)
            self.assertEqual(git('rev-parse', chain[1] + '^'), chain[0])
            self.assertEqual(git('rev-parse', chain[1] + '^{tree}'), tree)
            self.assertEqual(git('rev-parse', chain[0] + '^{tree}'), git('merge-tree', '--write-tree', base, first))
            self.assertEqual(queue.replay('7', base, head, tree), chain)
            self.assertNotEqual(queue.replay('8', base, head, tree)[-1], chain[-1])
            self.assertIn(f'Reviewed-PR: #7 at {head}', git('log', '-1', '--format=%B', chain[-1]))
            with self.assertRaises(ValueError):
                queue.replay('7', base, head, self.tree())

    def test_internal_tip_needs_writer_receipt_even_if_tree_matches(self):
        admission = dict(head='reviewed', landing=['first', 'tip'])
        with patch.object(queue, 'writer_confirmed', return_value=False) as receipt:
            for commit in ('first', 'reviewed', 'other'):
                self.assertFalse(queue.merged('7', admission, commit))
            receipt.assert_not_called()
            self.assertFalse(queue.merged('7', admission, 'tip'))
            receipt.return_value = True
            self.assertTrue(queue.merged('7', admission, 'tip'))

    def test_close_only_the_landed_head(self):
        pull = dict(state='open', node_id='pr', base=dict(ref='main'),
                    head=dict(sha='new', repo=dict(full_name='owner/repo')))
        with (patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo'),
              patch.object(github, 'api', return_value=pull), patch.object(queue, 'graphql') as close):
            queue.close_landed('7', 'old')
            close.assert_not_called()
            queue.close_landed('7', 'new')
            close.assert_called_once()

    def tree(self):
        return git('rev-parse', 'HEAD^{tree}')

    def ready(self, number, head, candidate=None):
        self.state['ready'][str(number)] = dict(head=head, base=self.state['commit'], tree=self.tree(),
                                                parent=self.state['generation'], candidate=candidate)

    def queue_head(self, number, path):
        git('checkout', '-q', '--detach', self.base)
        head = self.commit(path)
        git('update-ref', f'refs/pull/{number}/head', head)
        git('checkout', '-q', 'main')
        return dict(number=number, head=dict(sha=head))

    def test_each_candidate_has_only_main_and_its_own_head_as_parents(self):
        git('remote', 'add', 'origin', '.')
        pulls = [self.queue_head(i, f'packages/app{i}/patch') for i in (1, 2)]
        response = dict(statuses=[dict(context='RPM transaction', state='success')],
                        workflow_runs=[], workflow_run_id=42)
        with patch.object(github, 'api', return_value=response):
            for pull in pulls:
                queue.prepare(self.state, pull)
                attempt = self.state['attempts'][str(pull['number'])]
                self.assertEqual(git('rev-parse', attempt['source'] + '^1'), self.base)
                self.assertEqual(git('rev-parse', attempt['source'] + '^2'), pull['head']['sha'])
                self.assertEqual(attempt['tree'], git('rev-parse', pull['head']['sha'] + '^{tree}'))
            self.assertFalse(self.state['ready'])

    def test_new_main_can_reuse_bytes_but_needs_new_admission(self):
        git('remote', 'add', 'origin', '.')
        pull = self.queue_head(1, 'packages/app/patch')
        response = dict(statuses=[dict(context='RPM transaction', state='success')],
                        workflow_runs=[], workflow_run_id=42)
        with patch.object(github, 'api', return_value=response):
            queue.prepare(self.state, pull)
            old = self.state['attempts']['1']
            old['accepted'] = True
            self.state['commit'] = self.commit('docs/new.md')
            self.state['tree'] = self.tree()
            queue.prepare(self.state, pull)
            new = self.state['attempts']['1']
            self.assertEqual(new['previous']['source'], old['source'])
            self.assertNotEqual(new['tree'], old['tree'])
            self.assertNotIn('accepted', new)
            self.assertFalse(self.state['ready'])
            self.assertEqual(new['landing'], [new['source']])
            self.assertEqual(git('rev-parse', new['ref']), new['source'])
            self.assertEqual(git('rev-parse', new['source'] + '^'), self.state['commit'])
            with patch.object(queue, 'verified_result', return_value={'candidate': None}):
                queue.prepare(self.state, pull)
            ready = self.state['ready']['1']
            self.assertEqual(ready['head'], pull['head']['sha'])
            self.assertEqual(ready['landing'], [new['source']])

    @patch.dict(os.environ, COMPLETED_PREPARATION='42')
    def test_completion_notification_waits_for_the_dispatching_run_to_close(self):
        attempt = dict(source='source', ref='branch', run=42)
        status = dict(context='RPM transaction', state='success', target_url='runs/42', description='No RPM changes')
        run = dict(id=42, head_branch='branch', path='.github/workflows/ci.yml', head_sha='source',
                   event='workflow_dispatch', conclusion=None)
        responses = [{'statuses': [status]}, run, dict(run, conclusion='success')]
        with patch.object(github, 'api', side_effect=responses), patch.object(queue.time, 'sleep') as sleep:
            self.assertEqual(queue.evidence(attempt, self.state), {'candidate': None})
            sleep.assert_called_once_with(5)

    def test_failed_preparation_blocks_only_the_current_attempt(self):
        attempt = dict(source='source', ref='branch', run=42, generation='initial', head='head',
                       base=self.base, tree='tree')
        self.state['attempts']['1'] = attempt
        for run_id in (41, 42):
            status = dict(context='RPM transaction', state='failure', target_url=f'runs/{run_id}')
            run = dict(id=run_id, head_branch='branch', path='.github/workflows/ci.yml', head_sha='source',
                       event='workflow_dispatch', conclusion='failure')
            with patch.object(github, 'api', side_effect=[{'statuses': [status]}, run]):
                self.assertIsNone(queue.evidence(attempt, self.state))
            self.assertEqual('blocked' in attempt, run_id == 42)
        with patch.object(integration, 'read', return_value={'state': self.state}), \
                patch.object(integration.time, 'sleep') as sleep:
            with self.assertRaisesRegex(ValueError, 'failed in CI run 42'):
                integration.current_admission(1, 'head', self.base, 'tree')
            sleep.assert_not_called()

    def test_freshness_reads_once_without_waiting_or_dispatching(self):
        with (patch.object(integration, 'read', return_value=dict(state=self.state)) as read,
              patch.object(integration.time, 'sleep') as sleep, patch.object(github, 'api') as api):
            with self.assertRaisesRegex(ValueError, 'stale admission'):
                integration.current_admission(1, 'head', self.base, self.tree())
            read.assert_called_once()
            self.ready(1, 'head')
            self.assertIsNone(integration.current_admission(1, 'head', self.base, self.tree())['candidate'])
            with self.assertRaisesRegex(ValueError, 'publication'):
                integration.current_admission(1, 'head', 'new-base', self.tree())
            sleep.assert_not_called()
            api.assert_not_called()

    def test_unconfirmed_parent_cannot_supply_a_baseline(self):
        proposed = self.commit('docs/proposed.md')
        self.state['attempts']['1'] = dict(base=proposed, generation='initial', snapshot={'digest': 'future'})
        with self.assertRaisesRegex(ValueError, 'not confirmed'):
            integration.preparation_parent(self.state, proposed)

    def test_production_pin_accepts_only_covered_main_and_exact_indexes(self):
        docs = self.commit('docs/queue.md')
        pin = dict(main=docs, rolling=self.pin)
        with patch.object(integration, 'published', return_value=self.pin):
            self.assertEqual(production.initial(pin, 'url', docs)['commit'], docs)
            with self.assertRaisesRegex(ValueError, 'moved'):
                production.initial(pin, 'url', self.base)
            with self.assertRaisesRegex(ValueError, 'pinned'):
                production.initial(dict(pin, rolling=dict(self.pin, indexes={'aarch64': 'bad'})), 'url', docs)
            changed = self.commit('packages/app/package.yaml')
            with self.assertRaisesRegex(ValueError, 'cover'):
                production.initial(dict(pin, main=changed), 'url', changed)

    def test_queue_rebase_requires_exact_merge_commit_refs_and_marker(self):
        admission = dict(head='original', tree=self.tree(), base='parent')
        pull = dict(merged=True, mergeCommit={'oid': self.base}, baseRefName='main', headRefOid='original')
        with (patch.dict(os.environ, GITHUB_REPOSITORY='owner/project'),
              patch.object(queue, 'graphql') as query,
              patch.object(github, 'queued_source', return_value='group') as marker):
            query.return_value = {'repository': {'pullRequest': pull}}
            self.assertTrue(queue.merged('212', admission, self.base))
            self.assertEqual(query.call_args.kwargs, dict(owner='owner', repo='project', number=212))
            marker.assert_called_once_with(admission['tree'], 'parent', 212)
            marker.reset_mock()
            for change in [dict(merged=False), dict(mergeCommit=None), dict(mergeCommit={'oid': 'other'}),
                           dict(baseRefName='other'), dict(headRefOid='other')]:
                with self.subTest(change=change):
                    query.return_value = {'repository': {'pullRequest': dict(pull, **change)}}
                    self.assertFalse(queue.merged('212', admission, self.base))
            marker.assert_not_called()
            query.return_value = {'repository': {'pullRequest': pull}}
            marker.return_value = None
            self.assertFalse(queue.merged('212', admission, self.base))

    def test_direct_landing_never_uses_a_queue_marker_for_the_same_tree(self):
        admission = dict(head=self.base, tree=self.tree(), base='parent')
        pull = dict(merged=True, mergeCommit={'oid': self.base}, baseRefName='main', headRefOid=self.base)
        with (patch.dict(os.environ, GITHUB_REPOSITORY='rsturla/eternal-os'),
              patch.object(queue, 'graphql', return_value={'repository': {'pullRequest': pull}}),
              patch.object(github, 'queued_source', return_value='old') as marker,
              patch.object(queue, 'writer_confirmed', return_value=False) as receipt):
            self.assertFalse(queue.merged('212', admission, self.base))
            receipt.assert_called_once_with('212', admission, self.base)
            receipt.return_value = True
            self.assertTrue(queue.merged('212', admission, self.base))
            marker.assert_not_called()

    def test_prepared_queue_marker_requires_exact_pr_and_base(self):
        tree = self.tree()
        name = 'queued-tree-' + tree
        marker = dict(id=1, expired=False, name=name, workflow_run=dict(id=2))
        run = dict(head_sha=self.base, event='merge_group', path='.github/workflows/ci.yml',
                   repository=dict(full_name='owner/project'))
        responses = {f'actions/artifacts?name={name}&per_page=100': dict(artifacts=[marker]),
                     'actions/runs/2': run, f'commits/{self.base}': dict(commit=dict(tree=dict(sha=tree)))}
        with (patch.dict(os.environ, GITHUB_REPOSITORY='owner/project'),
              patch.object(github, 'api', side_effect=responses.__getitem__)):
            for suffix in ['213-parent', '212-other', '212-parent-extra', '212-parent']:
                run['head_branch'] = 'gh-readonly-queue/main/pr-' + suffix
                self.assertEqual(github.queued_source(tree, 'parent', 212),
                                 self.base if suffix == '212-parent' else None)

    def test_writer_receipt_matches_the_entire_preparation(self):
        admission = dict(head=self.base, tree=self.tree(), candidate=None)
        request = dict(pr=212, commit=self.base)
        with (patch.dict(os.environ, GITHUB_REPOSITORY='rsturla/eternal-os', GITHUB_REF='refs/heads/main'),
              patch.object(github, 'coordinator_post') as post):
            self.assertFalse(queue.writer_confirmed('212', admission, 'other'))
            post.assert_not_called()
            post.return_value = dict(request, ready=admission)
            self.assertTrue(queue.writer_confirmed('212', admission, self.base))
            body = integration.canonical(request)
            self.assertEqual(post.call_args.args[1:], ('urn:eternal:confirmed:' + integration.digest(body), body))
            post.return_value = dict(request, ready=dict(admission, tree='other'))
            self.assertFalse(queue.writer_confirmed('212', admission, self.base))

    def test_receipt_conflict_is_distinct_from_auth_failure(self):
        url = 'https://example.test/confirmed'
        for code, expected in [(409, github.CoordinatorConflict), (403, ValueError)]:
            error = urllib.error.HTTPError(url, code, 'error', {}, None)
            with (patch.dict(os.environ, ACTIONS_ID_TOKEN_REQUEST_URL=url, ACTIONS_ID_TOKEN_REQUEST_TOKEN='test'),
                  patch('urllib.request.urlopen', side_effect=[io.BytesIO(b'{"value":"test"}'), error]),
                  self.assertRaises(ValueError) as caught):
                github.coordinator_post(url, 'test', b'{}')
            self.assertIs(type(caught.exception), expected)

    def test_writer_receipt_waits_only_for_confirmation_conflicts(self):
        admission = dict(head=self.base, tree=self.tree(), candidate=None)
        receipt = dict(pr=212, commit=self.base, ready=admission)
        pending = github.CoordinatorConflict('pending')
        with (patch.dict(os.environ, GITHUB_REPOSITORY='rsturla/eternal-os', GITHUB_REF='refs/heads/main'),
              patch.object(queue.time, 'sleep') as sleep,
              patch.object(github, 'coordinator_post', side_effect=[pending, receipt]) as post):
            self.assertTrue(queue.writer_confirmed('212', admission, self.base))
            self.assertEqual(post.call_args_list[0], post.call_args_list[1])
            sleep.assert_called_once_with(1)
            sleep.reset_mock()
            post.side_effect = pending
            with self.assertRaises(github.CoordinatorConflict):
                queue.writer_confirmed('212', admission, self.base)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2, 4, 8, 15])
            sleep.reset_mock()
            post.side_effect = ValueError('forbidden')
            with self.assertRaisesRegex(ValueError, 'forbidden'):
                queue.writer_confirmed('212', admission, self.base)
            sleep.assert_not_called()

    def test_production_waits_for_verified_release_and_both_indexes(self):
        main = self.commit('packages/app/package.yaml')
        self.ready(1, 'head', dict(source='accepted', digest='candidate'))
        rolling = dict(commit=main, tree=self.tree(), manifest='next', indexes={'aarch64': 'a', 'x86_64': 'b'})
        receipt = dict(commit=main, tree=self.tree(), source='accepted', rolling=rolling)
        with patch.object(production, 'receipt', return_value=None) as read, \
                patch.object(integration, 'published', return_value=rolling):
            def advance():
                return production.advance(self.state, main, 'url', lambda *_: True)

            self.assertIsNone(advance())
            read.return_value = {}
            with self.assertRaisesRegex(ValueError, 'selection'):
                advance()
            for bad in [dict(receipt, source='another'), dict(receipt, rolling=dict(rolling, indexes={}))]:
                read.return_value = bad
                with self.assertRaisesRegex(ValueError, 'differs'):
                    advance()
            read.return_value = receipt
            after = advance()
            self.assertEqual(after['published'], rolling)
            self.assertEqual(after['generation'], 'next')
            self.assertEqual(after['ready'], {})
            self.assertEqual(after['unpublished'], [])

    def test_production_disallows_dispatch_receipts_and_wrong_branches(self):
        run = dict(path='.github/workflows/release.yml', head_sha=self.base, head_branch='main',
                   event='push', conclusion='success', repository=dict(full_name='repo'), id=42)
        runs = [dict(run, event='workflow_dispatch'), dict(run, head_branch='other'),
                dict(run, head_sha='other'), dict(run, conclusion='failure')]
        with patch.dict(os.environ, GITHUB_REPOSITORY='repo'), \
                patch.object(github, 'api', return_value={'workflow_runs': runs}), \
                patch.object(github, 'download') as download:
            self.assertIsNone(production.receipt(self.base))
            download.assert_not_called()
            runs.append(run)
            download.side_effect = lambda run, name, dest: (dest / 'pin.json').write_text('{}')
            self.assertEqual(production.receipt(self.base), {})

    def test_pipeline_change_can_prepare_and_confirm_without_package_publication(self):
        git('remote', 'add', 'origin', '.')
        pull = self.queue_head(7, 'services/pipeline/src/writer.ts')
        head = pull['head']['sha']
        response = dict(statuses=[dict(context='RPM transaction', state='success')],
                        workflow_runs=[], workflow_run_id=42)
        with patch.object(github, 'api', return_value=response):
            queue.prepare(self.state, pull)
        attempt = self.state['attempts']['7']
        self.assertEqual(attempt['tree'], git('rev-parse', head + '^{tree}'))
        git('merge', '--ff-only', head)
        self.ready(7, head)
        with patch.object(production, 'receipt', return_value={}), patch.object(github, 'queued_source') as marker:
            after = production.advance(self.state, head, 'url', lambda n, a, c: n == '7' and a['head'] == c)
            marker.assert_not_called()
        self.assertEqual(after['commit'], head)
        self.assertEqual(after['published'], self.pin)

    def test_toolchain_upgrade_requires_upstream_pin_and_nonempty_selection(self):
        git('remote', 'add', 'origin', '.')
        pin = 'd' * 40
        Path('.rpmx-revision').write_text(pin + '\n')
        git('add', '.rpmx-revision')
        git('commit', '-qm', 'pin')
        head = git('rev-parse', 'HEAD')
        git('update-ref', 'refs/pull/1/head', head)
        git('checkout', '-q', '--detach', self.base)
        response = dict(statuses=[dict(context='RPM transaction', state='success')],
                        workflow_runs=[], workflow_run_id=42)
        pull = dict(number=1, head=dict(sha=head))
        with patch.object(github, 'api', return_value=response), patch.object(queue, 'verify_upstream') as verify:
            queue.prepare(self.state, pull)
            verify.assert_called_once_with(pin)
        attempt = self.state['attempts']['1']
        self.assertEqual(attempt['rpmx'], pin)
        with patch.object(queue, 'outcome', return_value=({'description': 'No RPM changes'}, {'id': 42})):
            with self.assertRaisesRegex(ValueError, 'canary'):
                queue.evidence(attempt, self.state)
        with patch.object(queue.subprocess, 'check_output', return_value=json.dumps(
                dict(status='diverged', merge_base_commit=dict(sha=pin)))):
            with self.assertRaisesRegex(ValueError, 'upstream'):
                queue.verify_upstream(pin)
        self.commit('.rpmx-revision')
        with self.assertRaisesRegex(ValueError, 'invalid rpmx pin'):
            production.tool_revision(self.base, self.tree())

    def test_pipeline_path_cannot_hide_a_change_to_trusted_inputs(self):
        self.commit('services/pipeline/src/writer.ts')
        self.assertTrue(production.eligible(self.base, self.tree()))
        parent = git('rev-parse', 'HEAD')
        for path in ['.github/workflows/ci.yml', 'scripts/eternal_build/services/queue.py',
                     'services/coordinator/staging.json', 'services/pipeline-other/test.ts', '.rpmx-revision.bak']:
            with self.subTest(path=path):
                git('checkout', '-q', '--detach', parent)
                self.commit(path)
                self.assertFalse(production.eligible(self.base, self.tree()))

    def test_coordinator_sources_and_tests_can_prepare_but_deployment_inputs_cannot(self):
        git('remote', 'add', 'origin', '.')
        response = dict(statuses=[dict(context='RPM transaction', state='success')],
                        workflow_runs=[], workflow_run_id=42)
        for number, path in enumerate(['src/index.ts', 'test/sequence.test.ts'], 1):
            pull = self.queue_head(number, 'services/coordinator/' + path)
            with patch.object(github, 'api', return_value=response):
                queue.prepare(self.state, pull)
            self.assertEqual(self.state['attempts'][str(number)]['tree'],
                             git('rev-parse', pull['head']['sha'] + '^{tree}'))

        parent = self.commit('services/coordinator/src/github.ts')
        for path in ['services/coordinator/wrangler.jsonc', 'services/coordinator/staging.json',
                     'services/coordinator/package.json', 'services/coordinator/package-lock.json',
                     'services/coordinator/src-other/index.ts', '.github/workflows/coordinator.yml',
                     'scripts/eternal_build/services/queue.py']:
            with self.subTest(path=path):
                git('checkout', '-q', '--detach', parent)
                self.commit(path)
                self.assertFalse(production.eligible(self.base, self.tree()))

    def test_infrastructure_uses_pr_ci_without_dispatch_or_ref_cleanup(self):
        git('remote', 'add', 'origin', '.')
        pull = self.queue_head(7, 'scripts/eternal_build/services/queue.py')
        head = pull['head']['sha']
        status = dict(context='RPM transaction', state='success', description='No RPM changes',
                      target_url='https://github.com/rsturla/eternal-os/actions/runs/42')
        run = dict(id=42, repository=dict(id=1449535699), workflow_id=410486119,
                   path='.github/workflows/ci.yml', event='pull_request', head_sha=head,
                   run_attempt=1, conclusion='success')
        jobs = dict(jobs=[dict(name='Lint / Lint', head_sha=head, conclusion='success')])
        for change in [dict(head_sha=self.base), dict(event='workflow_dispatch'), dict(run_attempt=2)]:
            with patch.object(github, 'api', side_effect=[dict(statuses=[status]), run | change]):
                with self.assertRaisesRegex(ValueError, 'infrastructure PR workflow'):
                    queue.prepare(self.state, pull)
        with patch.object(github, 'api', side_effect=[dict(statuses=[status]), run, jobs]):
            queue.prepare(self.state, pull)
        self.assertEqual(queue.all_references(self.state), set())
        self.assertEqual(self.state['ready']['7']['lint'], 42)
        tree = self.state['ready']['7']['tree']
        self.assertIsNone(integration.lint_run(self.state, self.base, tree))
        with patch.object(production, 'receipt', return_value={}), patch.object(github, 'queued_source') as marker:
            with self.assertRaisesRegex(ValueError, 'unknown main tree'):
                production.advance(self.state, head, 'url', lambda *args: False)
            after = production.advance(self.state, head, 'url', lambda n, a, c: n == '7' and c == head)
            marker.assert_not_called()
        self.assertEqual(after['commit'], head)
        self.assertEqual(after['published'], self.pin)

    def test_rebased_infrastructure_requires_new_ci_even_for_the_same_tree(self):
        git('remote', 'add', 'origin', '.')
        pull = self.queue_head(7, 'scripts/build.py')
        original = pull['head']['sha']
        base = self.commit('docs/advance.md')
        self.state.update(commit=base, tree=self.tree())

        def prepare(head, run_id, *, lint_head=None):
            status = dict(context='RPM transaction', state='success', description='No RPM changes',
                          target_url=f'https://github.com/rsturla/eternal-os/actions/runs/{run_id}')
            run = dict(id=run_id, repository=dict(id=1449535699), workflow_id=410486119,
                       path='.github/workflows/ci.yml', event='pull_request', head_sha=head,
                       run_attempt=1, conclusion='success')
            jobs = dict(jobs=[dict(name='Lint / Lint', head_sha=lint_head or head, conclusion='success')])
            with patch.object(github, 'api', side_effect=[dict(statuses=[status]), run, jobs]):
                queue.prepare(self.state, pull)

        prepare(original, 42)
        tree = self.state['ready']['7']['tree']
        self.assertNotEqual(tree, git('rev-parse', original + '^{tree}'))
        self.assertIsNone(integration.lint_run(self.state, base, tree))
        rebased = git('commit-tree', tree, '-p', base, '-m', 'Rebase infrastructure')
        git('update-ref', 'refs/pull/7/head', rebased, original)
        pull['head']['sha'] = rebased
        self.assertFalse(production.direct_infrastructure(self.state, rebased, tree))
        with self.assertRaisesRegex(ValueError, 'infrastructure PR workflow'):
            prepare(original, 42)
        self.assertNotIn('7', self.state['ready'])
        with self.assertRaisesRegex(ValueError, 'missing infrastructure lint'):
            prepare(rebased, 43, lint_head=original)
        self.assertNotIn('7', self.state['ready'])
        self.assertNotIn('7', self.state['attempts'])
        prepare(rebased, 43)
        self.assertTrue(production.direct_infrastructure(self.state, rebased, tree))
        self.assertEqual(self.state['ready']['7']['lint'], 43)
        self.assertEqual(queue.all_references(self.state), set())

    def test_infrastructure_release_needs_writer_confirmation(self):
        from types import SimpleNamespace
        head = self.commit('scripts/build.py')
        self.ready(7, head)
        args = SimpleNamespace(commit=head, include_queue=True, run=None)
        with (patch.dict(os.environ, INTEGRATION_URL='test'),
              patch.object(integration, 'read', return_value=dict(state=self.state)),
              patch.object(github, 'api', return_value=dict(commit=dict(tree=dict(sha=self.tree())))),
              patch.object(github, 'outputs') as outputs,
              patch.object(queue, 'merged', side_effect=[False, True])):
            with self.assertRaisesRegex(ValueError, 'no unique integrated release'):
                github.candidate(args)
            outputs.assert_not_called()
            github.candidate(args)
            outputs.assert_called_once_with({'skip': True})

    def test_infrastructure_cannot_skip_package_selection(self):
        self.commit('scripts/build.py')
        head = self.commit('packages/app/patch')
        with self.assertRaisesRegex(ValueError, 'separate infrastructure'):
            queue.prepare_infrastructure(self.state, '7', head, self.tree(), [])
        self.ready(7, head)
        self.assertFalse(production.direct_infrastructure(self.state, head, self.tree()))

    def test_production_infrastructure_requires_queue_marker_for_previous_main(self):
        main = self.commit('.github/workflows/ci.yml')
        with patch.object(production, 'receipt', return_value={}), \
                patch.object(github, 'queued_source', return_value=None) as marker:
            with self.assertRaisesRegex(ValueError, 'marker'):
                production.advance(self.state, main, 'url', None)
            marker.assert_called_once_with(self.tree(), self.base)
            marker.return_value = 'queue'
            after = production.advance(self.state, main, 'url', None)
            self.assertEqual(after['commit'], main)
            self.assertEqual(after['published'], self.pin)

    def test_candidate_status_is_informational_and_deduplicated(self):
        attempt = dict(base=self.base, head='head', run=4)
        with (patch.dict(os.environ, GITHUB_SERVER_URL='https://github.com', GITHUB_REPOSITORY='owner/repo'),
              patch.object(github, 'api') as api):
            queue.report('1', attempt, False)
            queue.report('1', attempt, False)
            queue.report('1', attempt, True)
            self.assertEqual([call.args[1]['state'] for call in api.call_args_list], ['pending', 'success'])
            self.assertEqual(api.call_args.args[0], 'statuses/head')
            self.assertIn(self.base[:10], api.call_args.args[1]['description'])
            self.assertFalse(self.state['ready'])

    def test_missing_queue_client_returns_no_order(self):
        with (patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo'),
              patch.object(queue, 'graphql', side_effect=OSError('unavailable'))):
            self.assertEqual(queue.queue_order(), {})

    def test_queue_order_failure_preserves_background_preparation(self):
        self.check_background_order([self.queue_page(4, 'next'), TimeoutError('unavailable')], [1, 2, 3])

    def test_background_work_is_bounded_and_never_changes_queue_membership(self):
        self.check_background_order([self.queue_page(4, 'next'), self.queue_page(3, None)], [1, 4, 3])

    @staticmethod
    def queue_page(number, cursor):
        entries = dict(nodes=[dict(pullRequest=dict(number=number))],
                       pageInfo=dict(hasNextPage=bool(cursor), endCursor=cursor))
        return dict(repository=dict(mergeQueue=dict(entries=entries)))

    def check_background_order(self, pages, expected):
        git('remote', 'add', 'origin', '.')
        git('update-ref', 'refs/remotes/origin/main', self.base)
        pulls = [dict(self.queue_head(i, f'packages/app{i}/patch'), draft=False) for i in (1, 2, 3, 4)]
        for pull in pulls:
            pull['head']['repo'] = dict(full_name='owner/repo')
        self.state['attempts']['1'] = dict(
            base=self.base, head=pulls[0]['head']['sha'], generation='initial', tree='old-tree',
            ref='ci/rebuild/1/base/source/head', source='source', sent=queue.time.time(), run=9, count=1)
        record = dict(version=1, state=self.state)
        response = dict(statuses=[dict(context='RPM transaction', state='success')],
                        workflow_runs=[], workflow_run_id=42)

        def api(path, body=None):
            if path == 'git/ref/heads/main':
                return dict(object=dict(sha=self.base))
            return pulls if path.startswith('pulls?') else response

        with (patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo', PREPARATION_WINDOW='2', ROLLING_URL='url',
                         GITHUB_SERVER_URL='https://github.com'),
              patch.object(integration, 'read', return_value=record),
              patch.object(integration, 'save', side_effect=lambda old, state: dict(version=2, state=copy.deepcopy(state))) as save,
              patch.object(queue, 'evidence', side_effect=ValueError('missing accepted candidate')),
              patch.object(github, 'api', side_effect=api) as calls, patch.object(queue, 'graphql') as graphql):
            graphql.side_effect = pages
            queue.reconcile()
            self.assertEqual([c.kwargs['after'] for c in graphql.call_args_list], [None, 'next'])
            self.assertTrue(all(c.args[0].lstrip().startswith('query') for c in graphql.call_args_list))
            attempts = save.call_args.args[1]['attempts']
            self.assertEqual(set(attempts), set(map(str, expected)))
            paths = [c.args[0] for c in calls.call_args_list if c.args[0].startswith('statuses/')]
            self.assertEqual(paths, ['statuses/' + pulls[i - 1]['head']['sha'] for i in expected])
            self.assertEqual(attempts['1']['blocked'], 'missing accepted candidate')
            self.assertEqual(attempts['3']['reported'], ['pending', 42])
            reports = [c.args[1]['state'] for c in calls.call_args_list if c.args[0].startswith('statuses/')]
            self.assertEqual(reports, ['failure', 'pending', 'pending'])

    def test_expired_ready_candidate_cannot_displace_running_work(self):
        git('remote', 'add', 'origin', '.')
        git('update-ref', 'refs/remotes/origin/main', self.base)
        pulls = [dict(number=i, draft=False, head=dict(sha=str(i), repo=dict(full_name='owner/repo')))
                 for i in (1, 2)]
        for pull in pulls:
            number = str(pull['number'])
            self.state['attempts'][number] = dict(
                base=self.base, head=number, generation='initial', tree=self.tree(),
                ref=f'ci/rebuild/{number}/base/source/head', source='source', sent=queue.time.time(), run=9)
        self.ready(1, '1', dict(id=10))
        with (patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo', PREPARATION_WINDOW='1', ROLLING_URL='url'),
              patch.object(integration, 'read', return_value=dict(version=1, state=self.state)),
              patch.object(github, 'api', side_effect=[pulls, dict(object=dict(sha=self.base))]),
              patch.object(queue, 'queue_order') as order,
              patch.object(queue, 'evidence', return_value=None), patch.object(queue, 'report') as report,
              patch.object(integration, 'check_artifact', side_effect=ValueError('expired')) as verify):
            queue.reconcile()
            self.assertEqual(report.call_args.args[0], '2')
            verify.assert_not_called()
            order.assert_not_called()

    def test_recipe_conflict_is_reported_once_without_dispatch(self):
        git('remote', 'add', 'origin', '.')
        pull = self.queue_head(1, 'packages/app/patch')
        self.state['commit'] = self.commit('packages/app/package.yaml')
        response = dict(statuses=[dict(context='RPM transaction', state='success')])
        with (patch.dict(os.environ, GITHUB_SERVER_URL='https://github.com', GITHUB_REPOSITORY='owner/repo'),
              patch.object(github, 'api', return_value=response) as api):
            for _ in range(2):
                queue.prepare(self.state, pull)
                queue.report('1', self.state['attempts']['1'], False)
            self.assertEqual(api.call_count, 2)
            self.assertEqual(api.call_args.args[1]['state'], 'failure')
            self.assertIn('Rebase', api.call_args.args[1]['description'])
            self.assertFalse(self.state['ready'])

    def test_only_green_heads_can_start_builds(self):
        git('remote', 'add', 'origin', '.')
        pull = self.queue_head(1, 'packages/app/patch')
        status = dict(context='RPM transaction', state='failure')
        response = dict(statuses=[status], workflow_runs=[], workflow_run_id=13)
        with patch.object(github, 'api', return_value=response):
            queue.prepare(self.state, pull)
            self.assertFalse(self.state['attempts'])
            status['state'] = 'success'
            queue.prepare(self.state, pull)
            self.assertTrue(self.state['attempts']['1']['ref'].startswith('ci/rebuild/1/'))
            self.assertFalse(self.state['ready'])

    def test_crash_after_rebase_and_lost_push(self):
        self.commit('packages/app/package.yaml')
        merged = self.commit('packages/app/patch')
        self.ready(1, 'original-head', {'digest': 'new'})
        with self.assertRaisesRegex(ValueError, 'unknown'):
            integration.confirm(self.state, merged, lambda *_: False)
        first = integration.confirm(self.state, merged, lambda *_: True)
        replay = integration.confirm(self.state, merged, lambda *_: True)
        self.assertEqual(first, replay)
        self.assertEqual(len(first['unpublished']), 1)
        self.assertEqual(first['parent'], 'initial')
        self.assertEqual(first['unpublished'][0]['commit'], merged)
        self.assertIs(integration.confirm(first, merged, None), first)
        self.state = first
        docs = self.commit('docs/guide.md')
        self.ready(2, 'docs')
        after = integration.confirm(first, docs, lambda *_: True)
        self.assertEqual((after['commit'], after['generation'], len(after['unpublished'])), (docs, 'new', 1))
        self.assertEqual(after['unpublished'], first['unpublished'])

    def test_second_pr_must_prepare_again_and_recipe_overlap_blocks(self):
        git('checkout', '-qb', 'second')
        other = self.commit('packages/app/patch')
        self.ready(2, other)
        git('checkout', '-q', 'main')
        main = self.commit('packages/app/package.yaml')
        self.ready(1, 'first', {'digest': 'new'})
        after = integration.confirm(self.state, main, lambda *_: True)
        with self.assertRaisesRegex(ValueError, 'stale'):
            integration.admit(after, 2, other, self.base, self.tree())
        with self.assertRaisesRegex(ValueError, 'overlapping'):
            queue.check_overlap(Path.cwd(), main, other)

    def test_exact_parent_head_tree_and_late_cancellation(self):
        self.ready(5, 'head')
        for args in [(5, 'new', self.base, self.tree()), (5, 'head', self.base, 'unknown'),
                     (5, 'head', 'wrong', self.tree())]:
            with self.assertRaisesRegex(ValueError, 'stale'):
                integration.admit(self.state, *args)
        self.state['generation'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'stale'):
            integration.admit(self.state, 5, 'head', self.base, self.tree())
        ref = f'gh-readonly-queue/main/pr-5-{self.base}'
        with patch.dict(os.environ, GITHUB_REF_NAME=ref, INTEGRATION_URL='test'), \
                patch.object(github, 'check_title'), patch.object(github, 'api', side_effect=[
                    dict(title='docs', draft=False, state='open', base=dict(ref='main')),
                    dict(object=dict(sha='replacement'))]) as api:
            with self.assertRaisesRegex(ValueError, 'no longer current'):
                github.status(self.base, 'success', 'No RPM changes')
            self.assertTrue(all(len(call.args) == 1 for call in api.call_args_list))

    def test_stale_pin_or_swapped_pool_cannot_seed_a_build(self):
        with self.assertRaisesRegex(ValueError, 'pinned'):
            integration.seed(self.pin, dict(self.pin, indexes={'aarch64': 'changed'}), self.base)
        self.state['unpublished'] = [dict(inputs=4, pool='correct')]
        with patch.object(integration, 'read', return_value={'state': self.state}), \
                patch.object(github, 'api', return_value={'artifacts': [{'digest': 'changed'}]}), \
                patch.object(github, 'download') as download:
            with self.assertRaisesRegex(ValueError, 'digest'):
                integration.baseline('unreachable', self.base, Path('out'))
            download.assert_not_called()

    def test_preparation_never_dispatches_changed_workflows(self):
        git('checkout', '-qb', 'pr')
        head = self.commit('.github/workflows/ci.yml')
        git('checkout', '-q', 'main')
        git('merge', '--no-ff', '-qm', 'test merge', head)
        git('update-ref', 'refs/pull/1/head', head)
        git('remote', 'add', 'origin', '.')
        with patch.object(github, 'api', return_value={'statuses': [dict(context='RPM transaction', state='success')]}) as api:
            with self.assertRaisesRegex(ValueError, 'empty RPM transaction'):
                queue.prepare(self.state, dict(number=1, head=dict(sha=head)))
            api.assert_called_once_with(f'commits/{head}/status')
        self.assertFalse(git('branch', '--list', 'ci/rebuild/*'))

    @patch.dict(os.environ, GITHUB_EVENT_NAME='schedule')
    def test_off_branch_preparation_and_bounded_retries(self):
        git('checkout', '-qb', 'pr')
        head = self.commit('packages/app/package.yaml')
        git('checkout', '-q', 'main')
        git('merge', '--no-ff', '-qm', 'test merge', head)
        git('update-ref', 'refs/pull/1/head', head)
        git('remote', 'add', 'origin', '.')
        pull = dict(number=1, head=dict(sha=head))
        with patch.object(github, 'api', return_value=dict(
                statuses=[dict(context='RPM transaction', state='success')], workflow_run_id=7, workflow_runs=[])) as api, \
                patch.object(queue, 'evidence', return_value=None):
            queue.prepare(self.state, pull)
            queue.prepare(self.state, pull)
            self.assertEqual(api.call_count, 3)
            self.assertEqual(api.call_args.args[0], 'actions/workflows/ci.yml/dispatches')
            self.assertEqual(git('rev-parse', 'pr'), head)
            attempt = self.state['attempts']['1']
            attempt['sent'] = 0
            api.return_value['workflow_runs'] = [dict(head_branch=attempt['ref'], status='in_progress')]
            queue.prepare(self.state, pull)
            self.assertEqual(attempt['count'], 1)
            api.return_value['workflow_runs'] = []
            queue.prepare(self.state, pull)
            attempt['sent'] = 0
            with self.assertRaisesRegex(ValueError, 'retry limit'):
                queue.prepare(self.state, pull)
            self.assertEqual(attempt['count'], 2)
            with patch.object(integration, 'read', return_value={'state': self.state}):
                with self.assertRaisesRegex(ValueError, 'rerun Prepare queue'):
                    integration.current_admission(1, head, self.base, self.tree())
            with patch.dict(os.environ, GITHUB_EVENT_NAME='workflow_dispatch'):
                with patch.dict(os.environ, COMPLETED_PREPARATION='7'), self.assertRaisesRegex(ValueError, 'retry limit'):
                    queue.prepare(self.state, pull)
                queue.prepare(self.state, pull)
            self.assertEqual(attempt['count'], 3)
        job = dict(name='Lint / Lint', conclusion='success', head_sha=attempt['source'], head_branch=attempt['ref'])
        with patch.object(queue, 'evidence', return_value={'candidate': None}), \
                patch.object(github, 'api', return_value={'jobs': [job]}):
            queue.prepare(self.state, pull)
        self.assertEqual(integration.lint_run(self.state, self.base, self.tree()), 7)
        self.assertIsNone(integration.lint_run(self.state, head, self.tree()))
        self.assertIsNone(integration.lint_run(self.state, self.base, 'different-policy'))
        self.assertIsNone(integration.admit(self.state, 1, head, self.base, self.tree())['candidate'])

    def test_cleanup_survives_restart_and_lost_delete_reply(self):
        git('remote', 'add', 'origin', '.')
        ref = f'ci/rebuild/7/{self.base}/{self.base}/{self.base}'
        target = 'refs/heads/' + ref
        git('update-ref', target, self.base)
        attempt = dict(ref=ref, source=self.base)
        prior = dict(version=1, state=dict(self.state, attempts={'7': attempt}))

        def save(old, state):
            return dict(version=old['version'] + 1, state=json.loads(json.dumps(state)))

        with patch.object(integration, 'save', side_effect=save):
            record = queue.save_progress(prior, copy.deepcopy(self.state))
            self.assertEqual(record['state']['retired'], {ref: self.base})
            reused = queue.save_progress(record, copy.deepcopy(prior['state']))
            self.assertNotIn('retired', reused['state'])
        with patch.object(queue, 'git', side_effect=RuntimeError('offline')), patch.object(integration, 'save') as saved:
            with self.assertRaisesRegex(RuntimeError, 'offline'):
                queue.cleanup(record)
            saved.assert_not_called()
        self.assertEqual(git('rev-parse', ref), self.base)
        with patch.object(integration, 'save', side_effect=RuntimeError('interrupted')):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                queue.cleanup(record)
        self.assertFalse(git('branch', '--list', ref))
        with patch.object(queue, 'git', wraps=git) as calls, patch.object(integration, 'save') as saved:
            queue.cleanup(record)
            self.assertEqual([c.args[0] for c in calls.call_args_list], ['ls-remote'])
            self.assertNotIn('retired', saved.call_args.args[1])

    def test_cleanup_preserves_changed_and_unrelated_branches(self):
        git('remote', 'add', 'origin', '.')
        ref = f'ci/rebuild/9/{self.base}/{self.base}/{self.base}'
        moved = self.commit('docs/new.md')
        git('update-ref', 'refs/heads/' + ref, moved)
        record = dict(version=1, state=dict(self.state, retired={ref: self.base, 'main': moved}))
        with patch.object(integration, 'save'), patch.object(queue, 'git', wraps=git) as calls:
            queue.cleanup(record)
            self.assertEqual([c.args[0] for c in calls.call_args_list], ['ls-remote'])
        self.assertEqual(git('rev-parse', ref), moved)
        self.assertEqual(git('rev-parse', 'main'), moved)

    def test_dispatch_is_saved_before_processing_another_pull(self):
        pulls = [dict(number=n, draft=False, head=dict(sha='head', repo=dict(full_name='repo'))) for n in (1, 2)]
        record = dict(version=1, state=self.state)

        def prepare(state, pull):
            if pull['number'] == 2:
                raise RuntimeError('interrupted')
            state['attempts']['1'] = dict(run=42, base=self.base, head='head')

        with patch.dict(os.environ, GITHUB_REPOSITORY='repo'), patch.object(queue, 'git', return_value=self.base), \
                patch.object(integration, 'read', return_value=record), patch.object(integration, 'save') as save, \
                patch.object(github, 'api', return_value=pulls), patch.object(queue, 'prepare', side_effect=prepare):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                queue.reconcile()
            save.assert_called_once()
            self.assertEqual(save.call_args.args[1]['attempts']['1']['run'], 42)

    def test_lag_budget_allows_docs_but_stops_new_packages(self):
        attempt = dict(source='source', ref='branch', run=42)
        status = dict(context='RPM transaction', state='success', target_url='runs/42', description='accepted')
        run = dict(id=42, head_branch='branch', path='.github/workflows/ci.yml', head_sha='source',
                   event='workflow_dispatch', conclusion='success')
        self.state['unpublished'] = [{}, {}]
        with patch.dict(os.environ, MAX_UNPUBLISHED='2'), patch.object(github, 'api', side_effect=[
                {'statuses': [status]}, run, {'statuses': [status]}, run]):
            with self.assertRaisesRegex(ValueError, 'lag budget'):
                queue.evidence(attempt, self.state)
            status['description'] = 'No RPM changes'
            self.assertEqual(queue.evidence(attempt, self.state), {'candidate': None})

    def test_unrelated_publication_cannot_clear_lag(self):
        self.state['unpublished'] = [{'commit': 'accepted', 'source': 'head'}]
        with patch.object(queue.repository, 'read_remote', return_value=b'{"commit":"other"}'):
            self.assertIs(queue.published_parent(self.state, 'rolling'), self.state)
        raw = b'{"commit":"accepted","candidate_commit":"head","signature":"signed"}'
        pin = dict(self.pin, manifest=integration.digest(raw))
        with patch.object(queue.repository, 'read_remote', return_value=raw), \
                patch.object(integration, 'published', return_value=pin):
            after = queue.published_parent(self.state, 'rolling')
        self.assertEqual(len(after['unpublished']), 0)

    def test_docs_can_skip_publication_without_leapfrogging_pending_rpms(self):
        from types import SimpleNamespace
        self.state['unpublished'] = [dict(commit='earlier'), dict(commit='later')]
        args = SimpleNamespace(commit=self.base, include_queue=True, run=None)
        with patch.dict(os.environ, INTEGRATION_URL='test'), patch.object(integration, 'read', return_value=dict(state=self.state)), \
                patch.object(github, 'api', return_value=dict(commit=dict(tree=dict(sha=self.tree())))), patch.object(github, 'outputs') as outputs:
            github.candidate(args)
            outputs.assert_called_once_with({'skip': True})
            args.commit = self.state['commit'] = 'later'
            with self.assertRaisesRegex(ValueError, 'publish first'):
                github.candidate(args)

    def test_two_confirmations_are_published_in_order(self):
        for n in ('one', 'two'):
            main = self.commit(f'packages/{n}/package.yaml')
            self.ready(n, n, dict(digest=n, source=n))
            self.state = integration.confirm(self.state, main, lambda *_: True)
        first, second = self.state['unpublished']
        self.assertEqual(second['parent'], first['digest'])
        for item in (second, first):
            raw = json.dumps(dict(commit=item['commit'], candidate_commit=item['source'], signature='signed')).encode()
            with patch.object(queue.repository, 'read_remote', return_value=raw), \
                    patch.object(integration, 'published', return_value={'manifest': integration.digest(raw)}):
                after = queue.published_parent(self.state, 'rolling')
            if item == second:
                self.assertEqual(after['unpublished'], [])
            else:
                self.assertEqual(after['unpublished'], [second])
                self.assertEqual(after['generation'], 'two')

    def test_dispatch_only_retries_completed_failures(self):
        with patch.object(github, 'api', side_effect=[
                {'workflow_run_id': 1}, {'status': 'in_progress'},
                {'status': 'completed', 'conclusion': 'failure'}, {'workflow_run_id': 2},
                {'status': 'completed', 'conclusion': 'success'}]) as api:
            queue.stage_publication(self.state)
            api.assert_not_called()
            self.state['unpublished'] = [{'digest': 'first'}]
            for expected in (1, 1, 2, 2):
                queue.stage_publication(self.state)
                self.assertEqual(self.state['staging']['run'], expected)
            self.assertEqual(sum(len(c.args) == 2 for c in api.call_args_list), 2)

    def test_publisher_refuses_missing_parent_and_reordered_work(self):
        first = dict(digest='one', parent='initial')
        second = dict(digest='two', parent='one')
        with patch.object(publisher, 'read_pointer', return_value=({'accepted': 'other'}, 'tag')), \
                patch.object(publisher, 'restore') as restore:
            for pending in ([first, second], [second, first]):
                with self.assertRaisesRegex(ValueError, 'parent|non-contiguous'):
                    publisher.drain(None, 'test', 'prefix', dict(unpublished=pending), 'url')
            restore.assert_not_called()
