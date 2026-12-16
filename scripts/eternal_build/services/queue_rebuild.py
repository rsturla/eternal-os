"""Recover only queue entries the main controller removed for stale RPMs."""

import json
import os
import subprocess
import time

from eternal_build.adapters import github
from eternal_build.services import integration
from eternal_build.services.integration import git


def graphql(query, **variables):
    result = json.loads(subprocess.check_output(
        ['gh', 'api', 'graphql', '--input', '-'],
        input=json.dumps(dict(query=query, variables=variables)).encode()))
    if result.get('errors'):
        raise ValueError(result['errors'])
    return result['data']


def live(node):
    pr = graphql('''query($id:ID!) {
      node(id:$id) { ... on PullRequest {
        headRefOid baseRefName state isDraft mergeQueueEntry { id position }
        timelineItems(last:2, itemTypes:[ADDED_TO_MERGE_QUEUE_EVENT, REMOVED_FROM_MERGE_QUEUE_EVENT]) {
          nodes { ... on AddedToMergeQueueEvent { id }
                  ... on RemovedFromMergeQueueEvent { id reason actor { login } } }
        }
      } }
    }''', id=node)['node']
    # GitHub can briefly return a null event immediately after dequeue.
    # Reconcile again before deciding who removed the entry.
    events = ((pr or {}).get('timelineItems') or {}).get('nodes')
    if not isinstance(events, list) or any(not isinstance(event, dict) for event in events):
        raise ValueError('incomplete merge queue timeline')
    return pr


def eligible(pr, head):
    return (pr and pr['state'] == 'OPEN' and not pr['isDraft'] and pr['headRefOid'] == head
            and pr['baseRefName'] == 'main')


def owns_removal(pr, rebuild):
    if not eligible(pr, rebuild['head']) or pr['mergeQueueEntry']:
        return False
    events = pr['timelineItems']['nodes']
    return (len(events) == 2 and events[0]['id'] == rebuild['addition']
            and events[1].get('reason') == 'manual'
            and (events[1].get('actor') or {}).get('login') in ('github-actions', 'github-actions[bot]'))


def begin(state, pull, attempt):
    """Do not act on a provisional prediction, a retry from an old base or a vacant slot."""
    number = str(pull['number'])
    head, base = pull['head']['sha'], state['commit']
    if (pull.get('position') != 0 or attempt['future'] or attempt['head'] != head
            or attempt['base_tree'] != state['tree'] or attempt['generation'] != state['generation']):
        return False
    rebuilds = state.setdefault('rebuilds', {})
    last = rebuilds.get(number, {})
    count = last.get('count', 0)
    if count >= 2 or last.get('base') == base:
        attempt['blocked'] = 'Automatic rebuild limit reached. Refresh the PR against main.'
        return False
    node = pull['node_id']
    pr = live(node)
    if (not eligible(pr, head) or not pr['mergeQueueEntry'] or pr['mergeQueueEntry']['position'] != 1
            or github.api('git/ref/heads/main')['object']['sha'] != base):
        return False
    events = pr['timelineItems']['nodes']
    if not events or 'reason' in events[-1]:
        return False
    addition = events[-1]['id']
    tree = attempt['tree']
    source = git('-c', 'user.name=Queue recovery', '-c', 'user.email=queue@users.noreply.github.com',
                 'commit-tree', tree, '-p', base, '-p', head, '-m', f'Rebuild #{number} on {base}')
    ref = f'ci/rebuild/{number}/{base}/{source}/{head}'
    git('push', 'origin', f'{source}:refs/heads/{ref}')
    rebuilds[number] = dict(node=node, head=head, base=base, tree=tree, source=source, ref=ref,
                            count=count + 1, addition=addition, entry=pr['mergeQueueEntry']['id'],
                            generation=state['generation'], started=int(time.time()))
    state['ready'].pop(number, None)
    state['attempts'].pop(number)
    return True


def resume(number, rebuild, outcome):
    """A successful new CI run is transport only. Admission still requires preparation."""
    if rebuild.get('complete') or rebuild.get('blocked'):
        return
    if time.time() - rebuild['started'] > 86400:
        rebuild['blocked'] = 'Rebuild expired'
        return
    if rebuild.get('accepted'):
        if not owns_removal(live(rebuild['node']), rebuild):
            rebuild['blocked'] = 'Queue intent changed during preparation'
        return
    if 'run' not in rebuild:
        pr = live(rebuild['node'])
        if eligible(pr, rebuild['head']) and pr['mergeQueueEntry']:
            # A restart may find the original entry still queued. Never remove
            # a replacement entry, even if it has the same PR head.
            entry = pr['mergeQueueEntry']
            events = pr['timelineItems']['nodes']
            if (entry['id'] != rebuild['entry'] or not events or events[-1]['id'] != rebuild['addition']
                    or github.api('git/ref/heads/main')['object']['sha'] != rebuild['base']):
                rebuild['blocked'] = 'Queue entry or base changed before removal'
                return
            if entry['position'] != 1:
                return
            graphql('''mutation($id:ID!) {
              dequeuePullRequest(input:{id:$id}) { clientMutationId }
            }''', id=rebuild['node'])
            pr = live(rebuild['node'])
        if not owns_removal(pr, rebuild):
            print(f'::warning::Waiting for confirmed controller removal of #{number}')
            return
        dispatched = github.api('actions/workflows/ci.yml/dispatches', {
            'ref': rebuild['ref'], 'inputs': {'phase': 'start', 'pr_number': number}})
        rebuild['run'] = dispatched['workflow_run_id']
        return
    result = outcome(rebuild)
    if not result:
        return
    status, run = result
    root = github.api(f"actions/runs/{rebuild['run']}")
    if (root['head_sha'] != rebuild['source'] or root['head_branch'] != rebuild['ref']
            or root['path'] != '.github/workflows/ci.yml' or root['event'] != 'workflow_dispatch'
            or root['conclusion'] != 'success' or run['id'] == root['id']
            or status['description'] != 'RPM closure and acceptance passed'):
        rebuild['blocked'] = 'Missing successful rebuild and acceptance'
        return
    if not owns_removal(live(rebuild['node']), rebuild):
        rebuild['blocked'] = 'Queue intent changed during rebuild'
        return
    rebuild['accepted'] = True


def requeue(state, number, rebuild):
    """Only restore our own entry after persisting admission for confirmed main."""
    if not rebuild.get('accepted') or rebuild.get('complete') or rebuild.get('blocked'):
        return
    attempt = state['attempts'][number]
    admission = integration.admit(state, number, rebuild['head'], state['commit'], attempt['tree'])
    if admission['candidate']:
        integration.check_artifact(admission['candidate'])
    if github.api('git/ref/heads/main')['object']['sha'] != state['commit']:
        return
    if not owns_removal(live(rebuild['node']), rebuild):
        rebuild['blocked'] = 'Queue intent changed during preparation'
        return
    graphql('''mutation($id:ID!, $head:GitObjectID!) {
      enqueuePullRequest(input:{pullRequestId:$id, expectedHeadOid:$head, jump:false}) {
        mergeQueueEntry { id }
      }
    }''', id=rebuild['node'], head=rebuild['head'])
    rebuild['complete'] = True


def maintain(state, pulls, outcome):
    rebuilds = state.get('rebuilds', {})
    current = {str(p['number']): p for p in pulls}
    for number, rebuild in list(rebuilds.items()):
        pull = current.get(number)
        if (not pull or pull['draft'] or pull['head']['sha'] != rebuild['head']
                or (pull['head']['repo'] or {}).get('full_name') != os.environ['GITHUB_REPOSITORY']):
            del rebuilds[number]
            continue
        try:
            resume(number, rebuild, outcome)
        except (ValueError, subprocess.CalledProcessError) as error:
            print(f'::warning::Cannot reconcile rebuild for #{number}: {error}')
