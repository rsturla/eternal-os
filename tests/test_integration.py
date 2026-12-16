"""Queue races with real git trees and simulated GitHub events."""

from contextlib import chdir
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'scripts'), *sys.path]):
    from eternal_build.adapters import github
    from eternal_build.services import integration, production, publisher, queue, queue_rebuild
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

    def queue_head(self, number, path):
        git('checkout', '-q', '--detach', self.base)
        head = self.commit(path)
        git('update-ref', f'refs/pull/{number}/head', head)
        git('checkout', '-q', 'main')
        return dict(number=number, head=dict(sha=head))

    def test_three_predicted_trees_survive_rebases_without_another_dispatch(self):
        git('remote', 'add', 'origin', '.')
        pulls = [self.queue_head(i, f'docs/{i}.md') for i in (1, 2, 3)]
        with patch.object(github, 'api', return_value={'statuses': [], 'workflow_runs': [], 'workflow_run_id': 7}) as api:
            parent = None
            for pull in pulls:
                queue.prepare(self.state, pull, parent)
                attempt = self.state['attempts'][str(pull['number'])]
                self.assertEqual(git('rev-parse', attempt['source'] + '^2'), pull['head']['sha'])
                self.assertEqual(git('rev-parse', attempt['source'] + '^1'), parent[0] if parent else self.base)
                parent = queue.successor(attempt)
            self.assertEqual(len([c for c in api.call_args_list if c.args[0].endswith('dispatches')]), 3)
        # Simulate verified CI for all three trees. Only the first can enter.
        with patch.object(queue, 'evidence', return_value={'candidate': None}):
            parent = None
            for pull in pulls:
                attempt = self.state['attempts'][str(pull['number'])]
                job = dict(name='Lint / Lint', conclusion='success', head_sha=attempt['source'], head_branch=attempt['ref'])
                with patch.object(github, 'api', return_value={'jobs': [job]}):
                    queue.prepare(self.state, pull, parent)
                parent = queue.successor(attempt)
        self.assertEqual(list(self.state['ready']), ['1'])
        with patch.object(production, 'receipt', return_value={}), patch.object(github, 'api') as api:
            for i, pull in enumerate(pulls, 1):
                attempt = self.state['attempts'][str(i)]
                queue.prepare(self.state, pull)
                integration.admit(self.state, i, pull['head']['sha'], self.state['commit'], attempt['tree'])
                actual = self.commit(f'docs/{i}.md')
                self.assertNotEqual(actual, attempt['source'])
                self.assertEqual(self.tree(), attempt['tree'])
                self.state = production.advance(self.state, actual, 'url', lambda *_: True)
            api.assert_not_called()

    def test_reordered_queue_replaces_prediction_and_discards_old_evidence(self):
        git('remote', 'add', 'origin', '.')
        one, two = [self.queue_head(i, f'docs/{i}.md') for i in (1, 2)]
        with patch.object(github, 'api', return_value={'statuses': [], 'workflow_runs': [], 'workflow_run_id': 7}):
            queue.prepare(self.state, one)
            queue.prepare(self.state, two, queue.successor(self.state['attempts']['1']))
            old = self.state['attempts']['2']
            old['verified'] = dict(candidate=None)
            queue.prepare(self.state, two)
            new = self.state['attempts']['2']
            self.assertNotEqual(old['tree'], new['tree'])
            self.assertNotIn('verified', new)
            self.assertNotIn('2', self.state['ready'])

    def test_three_rpm_preparations_start_and_replan_on_the_accepted_parent(self):
        git('remote', 'add', 'origin', '.')
        pulls = [self.queue_head(i, f'packages/app{i}/patch') for i in (1, 2, 3)]
        attempts = self.state['attempts']
        with patch.object(github, 'api', return_value={'statuses': [], 'workflow_runs': [], 'workflow_run_id': 7}) as api:
            parent = None
            for pull in pulls:
                queue.prepare(self.state, pull, parent)
                parent = queue.successor(attempts[str(pull['number'])])
            self.assertEqual(len([c for c in api.call_args_list if c.args[0].endswith('dispatches')]), 3)
            self.assertTrue(all(a['generation'] == 'initial' for a in attempts.values()))
            self.assertEqual(attempts['3']['base'], attempts['2']['source'])
            attempts['1']['verified'] = dict(candidate=dict(digest='first', pool='sealed'))
            parent = queue.successor(attempts['1'])
            provisional = attempts['2']
            queue.prepare(self.state, pulls[1], parent)
            self.assertIs(attempts['2'], provisional)  # Let the running wave finish.
            provisional['verified'] = dict(candidate=dict(digest='provisional'))
            queue.prepare(self.state, pulls[1], parent)
            replacement = attempts['2']
            self.assertEqual(replacement['generation'], 'first')
            self.assertEqual(replacement['tree'], provisional['tree'])
            self.assertNotEqual(replacement['source'], provisional['source'])
            self.assertEqual(replacement['previous']['source'], provisional['source'])
            self.assertIn((provisional['ref'], provisional['source']), queue.references(attempts))
            self.assertNotIn('verified', replacement)
            self.assertFalse(self.state['ready'])
            self.assertEqual(queue.successor(replacement)[1]['pool'], 'sealed')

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

    def test_stale_validation_dequeues_rebuilds_and_requeues_the_exact_head(self):
        git('remote', 'add', 'origin', '.')
        pull = dict(self.queue_head(1, 'packages/app/patch'), position=0, node_id='PR')
        head = pull['head']['sha']
        with patch.object(github, 'api', return_value={'statuses': [], 'workflow_runs': [], 'workflow_run_id': 7}):
            queue.prepare(self.state, pull)
        attempt = self.state['attempts']['1']
        status = dict(context='RPM transaction', state='failure', target_url='runs/7',
                      description=github.REBUILD_REQUIRED)
        run = dict(id=7, head_branch=attempt['ref'], path='.github/workflows/ci.yml', head_sha=attempt['source'],
                   event='workflow_dispatch', conclusion='success')
        with patch.object(github, 'api', side_effect=[{'statuses': [status]}, run]):
            queue.prepare(self.state, pull)
        self.assertTrue(attempt['stale'])
        self.assertNotIn('blocked', attempt)
        pr = dict(state='OPEN', headRefOid=head, baseRefName='main', isDraft=False,
                  mergeQueueEntry=dict(position=1, id='entry'), timelineItems=dict(nodes=[dict(id='add')]))
        removed = dict(pr, mergeQueueEntry=None, timelineItems=dict(nodes=[
            dict(id='add'), dict(reason='manual', actor=dict(login='github-actions'))]))
        with patch.object(queue_rebuild, 'live', return_value=pr) as live, \
                patch.object(queue_rebuild, 'graphql') as mutation, patch.object(github, 'api') as api:
            api.return_value = dict(object=dict(sha=self.base))
            self.assertFalse(queue_rebuild.begin(self.state, dict(pull, position=None), attempt))
            self.assertFalse(queue_rebuild.begin(self.state, pull, dict(attempt, future=True)))
            self.assertFalse(queue_rebuild.begin(self.state, pull, dict(attempt, generation='other')))
            mutation.assert_not_called()
            self.assertTrue(queue_rebuild.begin(self.state, pull, attempt))
            mutation.assert_not_called()
            self.assertNotIn('1', self.state['attempts'])
            rebuild = self.state['rebuilds']['1']
            self.assertEqual(git('rev-parse', rebuild['source'] + '^{tree}'), attempt['tree'])
            self.assertEqual(git('rev-parse', rebuild['source'] + '^2'), head)
            live.return_value = dict(pr, mergeQueueEntry=dict(position=1, id='replacement'))
            cancelled = rebuild.copy()
            queue_rebuild.resume('1', cancelled, queue.outcome)
            self.assertIn('blocked', cancelled)
            mutation.assert_not_called()
            live.side_effect = [pr, removed, removed, removed]
            api.return_value = dict(workflow_run_id=10, object=dict(sha=self.base))
            queue_rebuild.resume('1', rebuild, queue.outcome)
            self.assertIn('dequeuePullRequest', mutation.call_args.args[0])
            self.assertTrue(api.call_args.args[1]['ref'].startswith('ci/rebuild/1/'))
            api.return_value = dict(statuses=[])
            queue_rebuild.resume('1', rebuild, queue.outcome)
            self.assertEqual(mutation.call_count, 1)
            root = dict(run, id=10, head_branch=rebuild['ref'], head_sha=rebuild['source'])
            accepted = dict(status, state='success', description='RPM closure and acceptance passed',
                            target_url='runs/12')
            api.side_effect = [dict(statuses=[accepted]), dict(root, id=12), root]
            queue_rebuild.resume('1', rebuild, queue.outcome)
            queue_rebuild.resume('1', rebuild, queue.outcome)
            self.assertTrue(rebuild['accepted'])
            self.assertEqual(mutation.call_count, 1)
            self.assertFalse(self.state['ready'])
            api.side_effect = None
            api.return_value = dict(statuses=[], workflow_runs=[], workflow_run_id=13)
            queue.prepare(self.state, pull)
            self.assertEqual(self.state['attempts']['1']['previous']['source'], rebuild['source'])
            with self.assertRaisesRegex(ValueError, 'stale admission'):
                queue_rebuild.requeue(self.state, '1', rebuild)
            self.ready(1, head)
            self.state['ready']['1']['tree'] = attempt['tree']
            live.side_effect = None
            live.return_value = removed
            api.return_value = dict(object=dict(sha='new-main'))
            queue_rebuild.requeue(self.state, '1', rebuild)
            self.assertEqual(mutation.call_count, 1)
            api.return_value = dict(object=dict(sha=self.base))
            queue_rebuild.requeue(self.state, '1', rebuild)
            queue_rebuild.requeue(self.state, '1', rebuild)
            self.assertEqual(mutation.call_count, 2)
            self.assertIn('jump:false', mutation.call_args.args[0])
            self.assertEqual(mutation.call_args.kwargs, dict(id='PR', head=head))
            self.assertFalse(queue_rebuild.begin(self.state, pull, attempt))
            self.assertIn('limit', attempt['blocked'])

    def test_incomplete_queue_event_retries_without_changing_intent(self):
        rebuild = dict(node='PR', head='head', addition='event', started=queue.time.time())
        state = dict(rebuilds={'1': rebuild.copy()})
        pull = dict(number=1, draft=False, head=dict(sha='head', repo=dict(full_name='owner/repo')))
        pr = dict(timelineItems=dict(nodes=[dict(id='event'), None]))
        for node in [pr, None, dict(timelineItems=None)]:
            with self.subTest(node=node), patch.dict('os.environ', GITHUB_REPOSITORY='owner/repo'), \
                    patch.object(queue_rebuild, 'graphql', return_value=dict(node=node)) as query:
                queue_rebuild.maintain(state, [pull], queue.outcome)
            query.assert_called_once()
            self.assertEqual(state['rebuilds']['1'], rebuild)

    def test_rebuild_cannot_restore_withdrawn_or_changed_intent(self):
        rebuild = dict(head='head', addition='event')
        removal = dict(reason='manual', actor=dict(login='github-actions'))
        pr = dict(state='OPEN', headRefOid='head', baseRefName='main', isDraft=False, mergeQueueEntry=None,
                  timelineItems=dict(nodes=[dict(id='event'), removal]))
        self.assertTrue(queue_rebuild.owns_removal(pr, rebuild))
        for change in [dict(headRefOid='new'), dict(state='CLOSED'), dict(isDraft=True), dict(baseRefName='dev'),
                       dict(mergeQueueEntry=dict(position=2)), dict(timelineItems=dict(nodes=[])),
                       dict(timelineItems=dict(nodes=[dict(id='other'), removal])),
                       dict(timelineItems=dict(nodes=[dict(id='event'), dict(removal, actor=dict(login='user'))]))]:
            self.assertFalse(queue_rebuild.owns_removal(dict(pr, **change), rebuild))

    def test_failure_cannot_start_rebuild_or_reenqueue(self):
        for ref in ('ci/rebuild/1/base/head', 'ci/prepare/1/base/head'):
            attempt = dict(source='sha', ref=ref, run=7, started=queue.time.time())
            status = dict(context='RPM transaction', state='failure', target_url='runs/7',
                          description=github.REBUILD_REQUIRED)
            run = dict(id=7, head_branch=ref, path='.github/workflows/ci.yml', head_sha='sha',
                       event='workflow_dispatch', conclusion='failure')
            with patch.object(github, 'api', side_effect=[dict(statuses=[status]), run]), \
                    patch.object(queue_rebuild, 'graphql') as mutation:
                queue_rebuild.resume('1', attempt, queue.outcome)
                self.assertIn('blocked', attempt)
                self.assertNotIn('stale', attempt)
                mutation.assert_not_called()

    def test_failed_preparation_blocks_only_the_current_attempt(self):
        attempt = dict(source='source', ref='branch', run=42, generation='initial', head='head',
                       base_tree=self.state['tree'], tree='tree', future=False)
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
                integration.wait_for_admission(1, 'head', self.base, 'tree')
            sleep.assert_not_called()

    def test_rpm_prediction_starts_on_rolling_then_requires_matching_release(self):
        main = self.commit('packages/app/package.yaml')
        attempt = dict(source=main, base=self.base, run=1)
        self.assertEqual(queue.successor(attempt), (main, None))
        candidate = dict(digest='candidate', source=main, inventory='expected', pool='sealed')
        attempt['verified'] = dict(candidate=candidate)
        base, snapshot = queue.successor(attempt)
        self.assertEqual(snapshot['pool'], 'sealed')
        self.ready(1, 'pr', candidate)
        ref = 'ci/prepare/2/future/head'
        self.state['attempts']['2'] = dict(ref=ref, base=base, future=True, generation='candidate', snapshot=snapshot)
        with patch.dict(os.environ, GITHUB_REF_NAME=ref):
            parent = integration.preparation_parent(self.state, base)
            self.assertEqual(parent['unpublished'], [snapshot])
        with patch.dict(os.environ, GITHUB_REF_NAME=ref + 'x'), self.assertRaisesRegex(ValueError, 'confirmed'):
            integration.preparation_parent(self.state, base)
        rolling = dict(commit=main, tree=self.tree(), manifest='published')
        pin = dict(commit=main, tree=self.tree(), source=main, rolling=rolling, inventory='changed')
        with patch.object(production, 'receipt', return_value=pin), patch.object(integration, 'published', return_value=rolling):
            after = production.advance(self.state, main, 'url', lambda *_: True)
            self.assertEqual(after['attempts'], {})
            pin['inventory'] = 'expected'
            after = production.advance(self.state, main, 'url', lambda *_: True)
            self.assertEqual(after['attempts']['2']['generation'], 'published')
            self.assertFalse(after['ready'])

    def test_wait_stops_on_withdrawal_or_replacement(self):
        for entry in (None, dict(id='replacement')):
            responses = [dict(repository=dict(pullRequest=dict(headRefOid='head', mergeQueueEntry=value)))
                         for value in (dict(id='entry'), entry)]
            with patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo'), \
                    patch.object(queue_rebuild, 'graphql', side_effect=responses), \
                    patch.object(integration, 'read', return_value=dict(state=self.state)), \
                    patch.object(github, 'api', return_value=dict(object=dict(sha=self.base))), \
                    patch.object(integration.time, 'sleep') as sleep:
                with self.assertRaisesRegex(ValueError, 'withdrawn or replaced'):
                    integration.wait_for_admission(1, 'head', self.base, self.tree())
                sleep.assert_called_once()

    def test_wait_extends_past_ten_minutes_and_stops_at_45(self):
        active = dict(repository=dict(pullRequest=dict(headRefOid='head', mergeQueueEntry=dict(id='entry'))))
        with patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo'), \
                patch.object(queue_rebuild, 'graphql', return_value=active), \
                patch.object(integration, 'read', return_value=dict(state=self.state)), \
                patch.object(github, 'api', return_value=dict(object=dict(sha=self.base))), \
                patch.object(integration.time, 'monotonic', side_effect=[0, 601, 2699, 2700]), \
                patch.object(integration.time, 'sleep') as sleep:
            with self.assertRaisesRegex(ValueError, 'no current preparation'):
                integration.wait_for_admission(1, 'head', self.base, self.tree())
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [15, 1])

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
        admission = dict(head='original', tree=self.tree())
        pull = dict(merged=True, mergeCommit={'oid': self.base}, baseRefName='main', headRefOid='original')
        with (patch.dict(os.environ, GITHUB_REPOSITORY='owner/project'),
              patch.object(queue_rebuild, 'graphql') as query,
              patch.object(github, 'queued_source', return_value='group') as marker):
            query.return_value = {'repository': {'pullRequest': pull}}
            self.assertTrue(queue.merged('212', admission, self.base))
            self.assertEqual(query.call_args.kwargs, dict(owner='owner', repo='project', number=212))
            marker.assert_called_once_with(admission['tree'])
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

    def test_production_prioritizes_queue_over_newer_pull_requests(self):
        pulls = [dict(number=i, draft=False, head=dict(repo=dict(full_name='owner/repo'))) for i in range(5)]
        nodes = [dict(pullRequest=dict(number=i)) for i in [4, 2]]
        result = dict(data=dict(repository=dict(mergeQueue=dict(entries=dict(nodes=nodes)))))
        with patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo'), \
                patch.object(production.subprocess, 'check_output', return_value=json.dumps(result)):
            window = production.window(pulls, 1, self.state)
            self.assertEqual([p['number'] for p in window], [4, 0, 1, 3])
            self.assertEqual(window[0]['position'], 0)
            self.assertTrue(all(p['preflight'] and p['position'] is None for p in window[1:]))

    def test_verified_rebuild_is_saved_before_reentry_without_another_dispatch(self):
        git('remote', 'add', 'origin', '.')
        pull = dict(self.queue_head(1, 'packages/app/patch'), draft=False, position=None, preflight=True)
        pull['head']['repo'] = dict(full_name='owner/repo')
        head = pull['head']['sha']
        rebuild = dict(ref='ci/rebuild/1/base/source/head', source='source', head=head, base=self.base,
                       tree=git('rev-parse', head + '^{tree}'), generation=self.state['generation'],
                       run=12, started=queue.time.time(), accepted=True)
        self.state['rebuilds'] = {'1': rebuild}
        record = dict(version=1, state=self.state)
        job = dict(name='Lint / Lint', conclusion='success', head_sha='source', head_branch=rebuild['ref'])
        saved = []

        def save(previous, state):
            saved.append(integration.admit(state, 1, head, self.base, rebuild['tree']))
            return dict(version=previous['version'] + 1, state=state)

        def requeue(state, number, recovery):
            self.assertTrue(saved)
            self.assertEqual(saved[-1]['lint'], 12)

        with (patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo', PREPARATION_WINDOW='3', ROLLING_URL='url'),
              patch.object(integration, 'read', return_value=record), patch.object(integration, 'save', side_effect=save),
              patch.object(production, 'advance', return_value=self.state),
              patch.object(production, 'window', return_value=[pull]),
              patch.object(queue_rebuild, 'maintain'), patch.object(queue_rebuild, 'requeue', side_effect=requeue) as restore,
              patch.object(queue, 'evidence', return_value={'candidate': None}),
              patch.object(github, 'api', side_effect=[[pull], dict(jobs=[job])])):
            git('update-ref', 'refs/remotes/origin/main', self.base)
            queue.reconcile()
            restore.assert_called_once()

    def test_only_green_unqueued_heads_can_start_builds(self):
        git('remote', 'add', 'origin', '.')
        pull = dict(self.queue_head(1, 'packages/app/patch'), position=None, preflight=True)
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
        with patch.object(github, 'api', return_value={'statuses': []}) as api:
            with self.assertRaisesRegex(ValueError, 'only supports'):
                queue.prepare(self.state, dict(number=1, head=dict(sha=head)))
            api.assert_called_once_with(f'commits/{head}/status')
        self.assertFalse(git('branch', '--list', 'ci/prepare/*'))

    @patch.dict(os.environ, GITHUB_EVENT_NAME='schedule')
    def test_off_branch_preparation_and_bounded_retries(self):
        git('checkout', '-qb', 'pr')
        head = self.commit('packages/app/package.yaml')
        git('checkout', '-q', 'main')
        git('merge', '--no-ff', '-qm', 'test merge', head)
        git('update-ref', 'refs/pull/1/head', head)
        git('remote', 'add', 'origin', '.')
        pull = dict(number=1, head=dict(sha=head))
        with patch.object(github, 'api', return_value={'statuses': [], 'workflow_run_id': 7, 'workflow_runs': []}) as api, \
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
                    integration.wait_for_admission(1, head, self.base, self.tree())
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

    def test_dispatch_is_saved_before_processing_another_pull(self):
        pulls = [dict(number=n, draft=False, head=dict(repo=dict(full_name='repo'))) for n in (1, 2)]
        record = dict(version=1, state=self.state)

        def prepare(state, pull):
            if pull['number'] == 2:
                raise RuntimeError('interrupted')
            state['attempts']['1'] = dict(run=42)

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
