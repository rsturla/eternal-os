"""Queue races with real git trees and simulated GitHub events."""

from contextlib import chdir
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'scripts'), *sys.path]):
    from eternal_build.adapters import github
    from eternal_build.services import integration, queue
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

    def tree(self):
        return git('rev-parse', 'HEAD^{tree}')

    def ready(self, number, head, candidate=None):
        self.state['ready'][str(number)] = dict(head=head, base=self.state['commit'], tree=self.tree(),
                                                parent=self.state['generation'], candidate=candidate)

    def test_crash_after_rebase_and_lost_push(self):
        self.commit('packages/app/package.yaml')
        merged = self.commit('packages/app/patch')
        self.ready(1, 'original-head', {'digest': 'new'})
        with self.assertRaisesRegex(ValueError, 'unknown'):
            integration.confirm(self.state, merged, lambda *_: False)
        first = integration.confirm(self.state, merged, lambda *_: True)
        replay = integration.confirm(self.state, merged, lambda *_: True)
        self.assertEqual(first, replay)
        self.assertEqual(first['lag'], 1)
        self.assertEqual(first['parent'], 'initial')
        self.assertEqual(first['snapshot']['commit'], merged)
        self.assertIs(integration.confirm(first, merged, None), first)
        self.state = first
        docs = self.commit('docs/guide.md')
        self.ready(2, 'docs')
        after = integration.confirm(first, docs, lambda *_: True)
        self.assertEqual((after['commit'], after['generation'], after['lag']), (docs, 'new', 1))
        self.assertEqual(after['snapshot'], first['snapshot'])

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
        self.state['snapshot'] = dict(inputs=4, pool='correct')
        with patch.object(integration, 'read', return_value={'state': self.state}), \
                patch.object(github, 'api', return_value={'artifacts': [{'digest': 'changed'}]}), \
                patch.object(github, 'download') as download:
            with self.assertRaisesRegex(ValueError, 'digest'):
                integration.baseline('unreachable', self.base, Path('out'))
            download.assert_not_called()

    def test_off_branch_preparation_and_bounded_retries(self):
        git('checkout', '-qb', 'pr')
        head = self.commit('packages/app/package.yaml')
        git('checkout', '-q', 'main')
        git('merge', '--no-ff', '-qm', 'test merge', head)
        git('update-ref', 'refs/pull/1/merge', 'HEAD')
        git('remote', 'add', 'origin', '.')
        pull = dict(number=1, head=dict(sha=head))
        with patch.object(github, 'api', return_value={'statuses': [], 'workflow_run_id': 7}) as api, \
                patch.object(queue, 'evidence', return_value=None):
            queue.prepare(self.state, pull)
            queue.prepare(self.state, pull)
            self.assertEqual(api.call_count, 2)
            self.assertEqual(api.call_args.args[0], 'actions/workflows/ci.yml/dispatches')
            self.assertEqual(git('rev-parse', 'pr'), head)
            attempt = self.state['attempts']['1']
            attempt['sent'] = 0
            queue.prepare(self.state, pull)
            attempt['sent'] = 0
            with self.assertRaisesRegex(ValueError, 'retry limit'):
                queue.prepare(self.state, pull)
            self.assertEqual(api.call_count, 3)
        job = dict(name='Lint / Lint', conclusion='success', head_sha=attempt['source'], head_branch=attempt['ref'])
        with patch.object(queue, 'evidence', return_value={'candidate': None}), \
                patch.object(github, 'api', return_value={'jobs': [job]}):
            queue.prepare(self.state, pull)
        self.assertEqual(integration.lint_run(self.state, self.base, self.tree()), 7)
        self.assertIsNone(integration.lint_run(self.state, head, self.tree()))
        self.assertIsNone(integration.lint_run(self.state, self.base, 'different-policy'))
        self.assertIsNone(integration.admit(self.state, 1, head, self.base, self.tree())['candidate'])

    def test_lag_budget_allows_docs_but_stops_new_packages(self):
        attempt = dict(source='source', ref='branch', run=42)
        status = dict(context='RPM transaction', state='success', target_url='runs/42', description='accepted')
        run = dict(id=42, head_branch='branch', path='.github/workflows/ci.yml', head_sha='source',
                   event='workflow_dispatch', conclusion='success')
        self.state['lag'] = 2
        with patch.dict(os.environ, MAX_UNPUBLISHED='2'), patch.object(github, 'api', side_effect=[
                {'statuses': [status]}, run, {'statuses': [status]}, run]):
            with self.assertRaisesRegex(ValueError, 'lag budget'):
                queue.evidence(attempt, self.state)
            status['description'] = 'No RPM changes'
            self.assertEqual(queue.evidence(attempt, self.state), {'candidate': None})

    def test_unrelated_publication_cannot_clear_lag(self):
        self.state.update(lag=1, snapshot={'commit': 'accepted', 'source': 'head'})
        with patch.object(queue.repository, 'read_remote', return_value=b'{"commit":"other"}'):
            self.assertIs(queue.published_parent(self.state, 'rolling'), self.state)
        raw = b'{"commit":"accepted","candidate_commit":"head","signature":"signed"}'
        pin = dict(self.pin, manifest=integration.digest(raw))
        with patch.object(queue.repository, 'read_remote', return_value=raw), \
                patch.object(integration, 'published', return_value=pin):
            after = queue.published_parent(self.state, 'rolling')
        self.assertEqual(after['lag'], 0)
        self.assertIsNone(after['snapshot'])
