"""Trusted main workflow. Read Git objects only, never execute a proposed tree."""

import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from eternal_build.adapters import github, repository
from eternal_build.planner.inputs import check_overlap
from eternal_build.services import integration, production, publication, queue_rebuild
from eternal_build.services.integration import git


def merged(number, admission, commit):
    # REST can omit merge_commit_sha after a queue rebase. Read the merge
    # commit and both refs together so confirmation still requires an exact SHA.
    owner, repo = os.environ['GITHUB_REPOSITORY'].split('/')
    result = queue_rebuild.graphql('''query($owner:String!, $repo:String!, $number:Int!) {
      repository(owner:$owner, name:$repo) {
        pullRequest(number:$number) { merged mergeCommit { oid } baseRefName headRefOid }
      }
    }''', owner=owner, repo=repo, number=int(number))
    pull = result['repository']['pullRequest']
    return bool(pull and pull['merged'] and pull['mergeCommit'] and pull['mergeCommit']['oid'] == commit
                and pull['baseRefName'] == 'main' and pull['headRefOid'] == admission['head']
                and github.queued_source(admission['tree']))


def outcome(attempt):
    """Ignore pending statuses, other workflows and failures from earlier retries."""
    source = attempt['source']
    statuses = github.api(f'commits/{source}/status')['statuses']
    status = next((s for s in statuses if s['context'] == 'RPM transaction'), None)
    if not status or status['state'] == 'pending':
        return None
    run_id = int(status['target_url'].split('/')[-1])
    run = github.api(f'actions/runs/{run_id}')
    # The last CI job can dispatch reconciliation before GitHub closes its run.
    if str(run_id) == os.getenv('COMPLETED_PREPARATION'):
        for _ in range(6):
            if run['conclusion']:
                break
            time.sleep(5)
            run = github.api(f'actions/runs/{run_id}')
    if (run['head_branch'] != attempt['ref'] or run['path'] != '.github/workflows/ci.yml' or run['head_sha'] != source
            or run['event'] != 'workflow_dispatch' or run['id'] < attempt['run'] or not run['conclusion']):
        return None
    if (status['state'] == 'failure' and status.get('description') == github.REBUILD_REQUIRED
            and run['conclusion'] == 'success' and run_id == attempt['run']
            and attempt['ref'].startswith('ci/prepare/')):
        attempt['stale'] = True
        return None
    if status['state'] != 'success' or run['conclusion'] != 'success':
        attempt['blocked'] = f"preparation failed in CI run {run['id']}"
        return None
    return status, run


def evidence(attempt, state):
    """Only a successful CI run on this exact preparation can admit its artifacts."""
    source = attempt['source']
    completed = outcome(attempt)
    if not completed:
        return None
    status, run = completed
    if status['description'] == 'No RPM changes':
        if run['id'] != attempt['run']:
            raise ValueError('empty selection must come from the dispatched start run')
        return {'candidate': None}
    if len(state['unpublished']) >= int(os.environ.get('MAX_UNPUBLISHED', '2')):
        attempt['blocked'] = 'publication lag budget exhausted'
        raise ValueError(attempt['blocked'])
    items = github.api(f"actions/runs/{run['id']}/artifacts?name=release-candidate")['artifacts']
    if len(items) != 1 or items[0]['expired']:
        raise ValueError('missing accepted candidate')
    item = items[0]
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        github.download(run['id'], 'release-candidate', directory, {run['id']: items})
        accepted = publication.verify_candidate(directory, attempt['tree'], source)
        inputs = int(json.loads((directory / 'candidate.json').read_bytes())['inputs'])
        pool = github.api(f'actions/runs/{inputs}/artifacts?name=acceptance-inputs')['artifacts']
        if len(pool) != 1 or pool[0]['expired'] or pool[0]['workflow_run']['head_sha'] != source:
            raise ValueError('sealed repository missing or belongs to another preparation')
        parent = attempt.get('snapshot') or (state['unpublished'][-1] if state['unpublished'] else state['published'])
        if set(accepted['arches']) != {'x86_64', 'aarch64'} or accepted['published']['commit'] != parent['commit']:
            raise ValueError('candidate baseline or architectures differ')
        return {'candidate': dict(run=run['id'], id=item['id'], digest=item['digest'], source=source,
                                  inputs=inputs, pool=pool[0]['digest'], state=repository.digest(directory / 'state.json'),
                                  inventory=production.predicted_inventory(accepted))}


def prepare(state, pull, parent=None):
    """Keep speculative evidence separate until the exact base reaches main."""
    number, head = str(pull['number']), pull['head']['sha']
    base, snapshot = parent or (state['commit'], None)
    future = base != state['commit']
    generation = snapshot['digest'] if snapshot else state['generation']
    base_tree = git('rev-parse', base + '^{tree}')
    attempt = state['attempts'].get(number, {})
    rebuild = state.get('rebuilds', {}).get(number, {})
    if not attempt and pull.get('preflight') and rebuild.get('accepted') and (
            rebuild['head'], rebuild['base'], rebuild.get('generation')) == (head, base, generation):
        # The existing run still needs the same candidate and lint checks as any preparation.
        attempt = {k: rebuild[k] for k in ('head', 'base', 'generation', 'source', 'ref', 'tree', 'run')}
        attempt.update(base_tree=base_tree, snapshot=None, count=1, sent=rebuild['started'])
        state['attempts'][number] = attempt
    previous = None
    if (attempt.get('head'), attempt.get('base_tree')) != (head, base_tree):
        attempt = {}
    if attempt and attempt['base'] != base:
        # A real GitHub rebase can have different ancestry than our prediction.
        check_overlap(Path.cwd(), base, head)
        if git('merge-tree', '--write-tree', base, head) != attempt['tree']:
            attempt = {}
    if attempt and attempt['generation'] != generation:
        # Keep an in-flight build alive. Its output can supply binaries and
        # locks, but only a new plan against the new parent can admit them.
        state['ready'].pop(number, None)
        if attempt.get('run'):
            if attempt.get('verified') or outcome(attempt):
                previous = dict(ref=attempt['ref'], source=attempt['source'], tree=attempt['tree'])
            elif not attempt.get('blocked') and not attempt.get('stale') and time.time() - attempt['sent'] < 3600:
                return
        attempt = {}
    if attempt.get('verified') and attempt['verified']['candidate']:
        try:
            integration.check_artifact(attempt['verified']['candidate'])
        except ValueError:
            attempt = {}
    # A build-capable dispatch must never retry while the PR is queued.
    if attempt and not pull.get('preflight') and attempt['ref'].startswith('ci/rebuild/') and not (
            attempt.get('verified') or time.time() - attempt['sent'] < 3600):
        attempt = {}
    if attempt.get('stale') and pull.get('preflight'):
        attempt = {}
    if not attempt or future:
        state['ready'].pop(number, None)
    if not attempt:
        state['attempts'].pop(number, None)
        statuses = github.api(f'commits/{head}/status')['statuses']
        rpm = next((s['state'] for s in statuses if s['context'] == 'RPM transaction'), None)
        if rpm == 'pending' or (pull.get('preflight') and rpm != 'success'):
            return
        # GitHub's refs/pull/N/merge may still name a much older main commit.
        # Fetch only the head. Do not check out or execute the proposed tree.
        git('fetch', '--no-tags', 'origin', f'refs/pull/{number}/head')
        if git('rev-parse', 'FETCH_HEAD') != head:
            raise ValueError('pull request head changed during preparation')
        check_overlap(Path.cwd(), base, head)
        tree = git('merge-tree', '--write-tree', base, head)
        if not production.eligible(base, tree):
            raise ValueError('automatic preparation only supports packages and documentation')
        source = git('-c', 'user.name=Queue preparation', '-c', 'user.email=queue@users.noreply.github.com',
                     'commit-tree', tree, '-p', base, '-p', head, '-m', f'Prepare #{number} on {generation}')
        if previous and previous['tree'] != tree:
            previous = None
        if not previous and (rebuild.get('accepted') or rebuild.get('complete')) and rebuild['head'] == head:
            previous = {key: rebuild[key] for key in ('ref', 'source', 'tree')}
        kind = 'rebuild' if pull.get('preflight') else 'prepare'
        ref = f'ci/{kind}/{number}/{base}/{source}/{head}'
        target = 'refs/heads/' + ref
        remote = git('ls-remote', 'origin', target).split()
        observed = remote[0] if remote else ''
        git('push', f'--force-with-lease={target}:{observed}', 'origin', f'{source}:{target}')
        attempt = dict(ref=ref, source=source, tree=tree, count=0, sent=0, base=base, head=head,
                       base_tree=base_tree, generation=generation, snapshot=snapshot)
        if previous:
            attempt['previous'] = previous
        state['attempts'][number] = attempt
    ref = attempt['ref']
    attempt['future'] = future
    attempt.pop('blocked', None)
    if attempt.get('stale'):
        return
    if not attempt.get('verified') and attempt.get('run') and (result := evidence(attempt, state)):
        jobs = github.api(f"actions/runs/{attempt['run']}/jobs")['jobs']
        if not any(job['name'] == 'Lint / Lint' and job['conclusion'] == 'success'
                   and job['head_sha'] == attempt['source'] and job['head_branch'] == ref for job in jobs):
            raise ValueError('missing successful lint on the prepared merge')
        attempt['verified'] = result
        attempt.pop('previous', None)
    if attempt.get('verified'):
        if not future:
            state['ready'][number] = dict(head=head, base=base, tree=attempt['tree'], lint=attempt['run'],
                                          parent=state['generation'], **attempt['verified'])
        return
    if attempt.get('stale') or time.time() - attempt['sent'] < 3600:
        return
    # A start job may have finished while a build or acceptance wave is
    # still running. Check the whole preparation, including orphaned runs.
    runs = github.api(f"actions/workflows/ci.yml/runs?head_sha={attempt['source']}&per_page=100")['workflow_runs']
    if any(run['head_branch'] == ref and run['status'] != 'completed' for run in runs):
        return
    manual = os.getenv('GITHUB_EVENT_NAME') == 'workflow_dispatch' and not os.getenv('COMPLETED_PREPARATION')
    if attempt['count'] >= 2 and not manual:
        attempt['blocked'] = 'preparation retry limit reached; rerun Prepare queue'
        raise ValueError(attempt['blocked'])
    dispatched = github.api('actions/workflows/ci.yml/dispatches', {
        'ref': ref, 'inputs': {'phase': 'start', 'pr_number': number}})
    attempt.pop('blocked', None)
    attempt.update(run=dispatched['workflow_run_id'], sent=int(time.time()), count=attempt['count'] + 1)


def published_parent(state, url):
    # A lagging or unreachable publisher is not on the admission path.
    pending = state['unpublished']
    if not pending:
        return state
    raw = repository.read_remote(url + '/build-state.json', lambda f: f.read())
    manifest = json.loads(raw)
    # Several ordered publications may finish between two reconciliations.
    for index, snapshot in enumerate(pending):
        if (manifest.get('signature') and manifest.get('commit') == snapshot['commit']
                and manifest.get('candidate_commit') == snapshot['source']):
            break
    else:
        return state
    pin = integration.published(url)
    if pin['manifest'] != integration.digest(raw):
        raise ValueError('publication changed while verifying the parent')
    return dict(state, published=pin, unpublished=pending[index + 1:])


def stage_publication(state):
    """Remember the dispatch so scheduled reconciliation only retries failed runs."""
    if not state['unpublished']:
        return
    target = state['unpublished'][-1]['digest']
    last = state.get('staging')
    if last and last['target'] == target:
        run = github.api(f"actions/runs/{last['run']}")
        if run['status'] != 'completed' or run['conclusion'] == 'success':
            return
    run = github.api('actions/workflows/publish-staging.yml/dispatches', {'ref': 'build-infrastructure'})
    state['staging'] = dict(target=target, run=run['workflow_run_id'])


def successor(attempt):
    """Extend the Git chain immediately using the latest available RPM snapshot."""
    if not attempt or not attempt.get('run') or attempt.get('blocked'):
        return None
    result = attempt.get('verified')
    snapshot = attempt.get('snapshot')
    if result and result['candidate']:
        candidate = result['candidate']
        snapshot = dict(candidate, commit=attempt['source'])
    return attempt['source'], snapshot


def reconcile():
    record = integration.read()
    main = git('rev-parse', 'origin/main')
    size = int(os.getenv('PREPARATION_WINDOW', '0'))
    bootstrap = os.getenv('BOOTSTRAP') == 'true'
    if not record['version'] or bootstrap:
        pin = json.loads(os.environ['INTEGRATION_PIN'])
        url = os.environ['ROLLING_URL']
        seed = production.initial(pin, url, main) if size else integration.seed(pin, integration.published(url), main)
        if record['state'] and record['state'].get('unpublished'):
            raise ValueError('cannot reseed unpublished generations')
        record = integration.save(record, seed)
        if bootstrap:
            if integration.read() != record:
                raise ValueError('coordinator did not persist the pinned main tree')
            print('Verified main coordinator at', main)
            return
    previous = all_references(record['state'])
    if size:
        state = production.advance(record['state'], main, os.environ['ROLLING_URL'], merged)
        if state is None:
            return
    else:
        state = integration.confirm(record['state'], main, merged)
    confirmed = state != record['state']
    if confirmed:
        record = integration.save(record, state)
    state = copy.deepcopy(record['state'])
    if state['unpublished'] and (os.getenv('GITHUB_EVENT_NAME') == 'schedule'
                              or os.getenv('COMPLETED_WORKFLOW') == 'Release'):
        try:
            state = published_parent(state, os.environ['ROLLING_URL'])
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            print(f'::warning::Keeping sealed snapshot: {error}')
    retry = os.getenv('GITHUB_EVENT_NAME') in ('schedule', 'workflow_dispatch')
    if os.getenv('STAGE_PUBLICATION') == 'true' and (confirmed or retry):
        try:
            stage_publication(state)
            if state != record['state']:
                record = integration.save(record, state)
        except subprocess.CalledProcessError as error:
            print(f'::warning::Staging dispatch will retry on the next reconciliation: {error}')
    pulls: list[dict] = []
    while True:
        page = github.api(f'pulls?state=open&base=main&per_page=100&page={len(pulls) // 100 + 1}')
        pulls.extend(page)
        if len(page) < 100:
            break
    for number in set(state['attempts']) - {str(p['number']) for p in pulls}:
        state['attempts'].pop(number)
        state['ready'].pop(number, None)
    if size:
        queue_rebuild.maintain(state, pulls, outcome)
        if state != record['state']:
            record = integration.save(record, state)
        pulls = production.window(pulls, size, state)
    spare = 2
    parent = None
    expected = 0
    for pull in pulls:
        position = pull.get('position')
        if position is not None and (position != expected or (position and not parent)):
            continue
        if position is None:
            parent = None
        if pull['draft'] or (pull['head']['repo'] or {}).get('full_name') != os.environ['GITHUB_REPOSITORY']:
            continue
        number = str(pull['number'])
        recovery = state.get('rebuilds', {}).get(number)
        recovering = position is None and recovery and recovery.get('accepted') and not (
            recovery.get('complete') or recovery.get('blocked'))
        if recovery and not recovering and (position is None or not (
                recovery.get('complete') or recovery.get('blocked'))):
            continue
        if pull.get('preflight') and not recovering and (
                not spare or state['ready'].get(number, {}).get('head') == pull['head']['sha']):
            continue
        before = state['attempts'].get(number, {}).get('run')
        try:
            if parent:
                prepare(state, pull, parent)
            else:
                prepare(state, pull)
            attempt = state['attempts'].get(number, {})
            if recovering and number in state['ready']:
                if state != record['state']:
                    record = integration.save(record, state)
                queue_rebuild.requeue(state, number, recovery)
            elif pull.get('preflight') and not recovering and attempt and not (
                    attempt.get('verified') or attempt.get('blocked') or attempt.get('stale')):
                spare -= 1
            if size and attempt.get('stale') and queue_rebuild.begin(state, pull, attempt):
                # Persist the exact queue entry before asking GitHub to remove it.
                record = integration.save(record, state)
                queue_rebuild.resume(number, state['rebuilds'][number], outcome)
                record = integration.save(record, state)
                # Give the next entry its own pass without waiting for PR CI.
                github.api('actions/workflows/queue.yml/dispatches', {
                    'ref': 'main', 'inputs': {'completed_run': str(attempt['run'])}})
                break  # Remaining positions were computed before the removal.
            if position is not None:
                expected += 1
                parent = successor(state['attempts'].get(number))
        except (ValueError, subprocess.CalledProcessError) as error:
            parent = None
            print(f"::warning::PR #{number} cannot be prepared: {error}")
        if state['attempts'].get(number, {}).get('run') != before:
            record = integration.save(record, state)
    if state != record['state']:
        integration.save(record, state)
    # A replacement planner must still be able to fetch its provisional SHA.
    for ref, source in (previous - all_references(state)):
        target = 'refs/heads/' + ref
        git('push', f'--force-with-lease={target}:{source}', 'origin', ':' + target)


def all_references(state):
    return references(state['attempts']) | references(state.get('rebuilds', {}))


def references(attempts):
    return {(entry['ref'], entry['source']) for attempt in attempts.values()
            for entry in (attempt, attempt.get('previous')) if entry}


if __name__ == '__main__':
    reconcile()
