"""Trusted main workflow. Read Git objects only, never execute a proposed tree."""

import copy
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
import time

from eternal_build.adapters import github, repository
from eternal_build.planner.inputs import check_overlap
from eternal_build.services import integration, production, publication
from eternal_build.services.integration import git


def graphql(query, *, timeout=None, **variables):
    result = json.loads(subprocess.check_output(
        ['gh', 'api', 'graphql', '--input', '-'],
        input=json.dumps(dict(query=query, variables=variables)).encode(), timeout=timeout))
    if result.get('errors'):
        raise ValueError(result['errors'])
    return result['data']


def merged(number, admission, commit):
    # GitHub cannot infer a merge when the original head is not an ancestor.
    # The signed receipt binds the reviewed head and the exact prepared tip.
    if admission.get('landing'):
        return commit == admission['landing'][-1] and writer_confirmed(number, admission, commit)
    # REST can omit merge_commit_sha after a queue rebase. Read the merge
    # commit and both refs together so confirmation still requires an exact SHA.
    owner, repo = os.environ['GITHUB_REPOSITORY'].split('/')
    result = graphql('''query($owner:String!, $repo:String!, $number:Int!) {
      repository(owner:$owner, name:$repo) {
        pullRequest(number:$number) { merged mergeCommit { oid } baseRefName headRefOid }
      }
    }''', owner=owner, repo=repo, number=int(number))
    pull = result['repository']['pullRequest']
    if not (pull and pull['merged'] and pull['mergeCommit'] and pull['mergeCommit']['oid'] == commit
            and pull['baseRefName'] == 'main' and pull['headRefOid'] == admission['head']):
        return False
    # A previous merge group can have the same tree as a direct landing.
    if commit == admission['head'] and os.environ['GITHUB_REPOSITORY'] == 'rsturla/eternal-os':
        return writer_confirmed(number, admission, commit)
    return bool(github.queued_source(admission['tree'], admission['base'], int(number)))


def writer_confirmed(number, admission, commit):
    tip = admission.get('landing', [admission['head']])[-1]
    if (os.environ['GITHUB_REPOSITORY'] != 'rsturla/eternal-os' or tip != commit
            or os.getenv('GITHUB_REF') != 'refs/heads/main'):
        return False
    request = dict(pr=int(number), commit=commit)
    body = integration.canonical(request)
    url = 'https://eternal-pipeline-confirmed-production.robertsturla.workers.dev/confirmed'
    audience = 'urn:eternal:confirmed:' + integration.digest(body)
    # The push can start Release before the writer finishes its post-push
    # checks. Retry only this read, always for the original commit and PR.
    for delay in (1, 2, 4, 8, 15, None):
        try:
            return github.coordinator_post(url, audience, body) == dict(request, ready=admission)
        except github.CoordinatorConflict:
            if delay is None:
                raise
            time.sleep(delay)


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
    if status['state'] != 'success' or run['conclusion'] != 'success':
        attempt['blocked'] = f"preparation failed in CI run {run['id']}"
        return None
    return status, run


def verify_upstream(revision):
    try:
        result = json.loads(subprocess.check_output([
            'gh', 'api', f'repos/rsturla/rpmx/compare/{revision}...main?per_page=1'], timeout=15))
    except subprocess.TimeoutExpired as error:
        raise ValueError('rpmx upstream verification timed out') from error
    if (result['status'] not in ('ahead', 'identical')
            or result['merge_base_commit']['sha'] != revision):
        raise ValueError('rpmx pin is not on upstream main')


def evidence(attempt, state):
    """Only a successful CI run on this exact preparation can admit its artifacts."""
    source = attempt['source']
    completed = outcome(attempt)
    if not completed:
        return None
    status, run = completed
    if status['description'] == 'No RPM changes':
        if attempt.get('rpmx'):
            raise ValueError('rpmx upgrade requires an accepted canary')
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
        accepted = publication.verify_candidate(directory, attempt['tree'], source, rpmx=attempt.get('rpmx'))
        inputs = int(json.loads((directory / 'candidate.json').read_bytes())['inputs'])
        pool = github.api(f'actions/runs/{inputs}/artifacts?name=acceptance-inputs')['artifacts']
        if len(pool) != 1 or pool[0]['expired'] or pool[0]['workflow_run']['head_sha'] != source:
            raise ValueError('sealed repository missing or belongs to another preparation')
        parent = state['unpublished'][-1] if state['unpublished'] else state['published']
        if set(accepted['arches']) != {'x86_64', 'aarch64'} or accepted['published']['commit'] != parent['commit']:
            raise ValueError('candidate baseline or architectures differ')
        return {'candidate': dict(run=run['id'], id=item['id'], digest=item['digest'], source=source,
                                  inputs=inputs, pool=pool[0]['digest'], state=repository.digest(directory / 'state.json'))}


def verified_result(attempt, state):
    result = evidence(attempt, state)
    if result:
        jobs = github.api(f"actions/runs/{attempt['run']}/jobs")['jobs']
        if not any(job['name'] == 'Lint / Lint' and job['conclusion'] == 'success'
                   and job['head_sha'] == attempt['source'] and job['head_branch'] == attempt['ref'] for job in jobs):
            raise ValueError('missing successful lint on the prepared merge')
    return result


def prepare_infrastructure(state, number, head, tree, statuses):
    """Use the head's own empty PR run. Never dispatch infrastructure on a privileged rebuild ref."""
    base = state['commit']
    if git('diff', '--no-renames', '--name-only', '-z', base, tree, '--', 'packages', '.rpmx-revision'):
        raise ValueError('separate infrastructure changes from RPM inputs')
    status = next(s for s in statuses if s['context'] == 'RPM transaction')
    prefix = 'https://github.com/rsturla/eternal-os/actions/runs/'
    link = status.get('target_url') or ''
    if (status.get('description') != 'No RPM changes' or not link.startswith(prefix)
            or not link[len(prefix):].isdigit()):
        raise ValueError('expected an empty RPM transaction from PR CI')
    run_id = int(link[len(prefix):])
    run = github.api(f'actions/runs/{run_id}')
    if (run['id'] != run_id or run['repository']['id'] != 1449535699 or run['workflow_id'] != 410486119
            or run['path'] != '.github/workflows/ci.yml' or run['event'] != 'pull_request'
            or run['head_sha'] != head or run['run_attempt'] != 1 or run['conclusion'] != 'success'):
        raise ValueError('missing successful infrastructure PR workflow')
    jobs = github.api(f'actions/runs/{run_id}/jobs')['jobs']
    if not any(j['name'] == 'Lint / Lint' and j['conclusion'] == 'success' and j['head_sha'] == head for j in jobs):
        raise ValueError('missing infrastructure lint')
    # An empty ref owns no branch. Only a current head can land with this evidence.
    state['attempts'][number] = dict(head=head, base=base, generation=state['generation'], tree=tree,
                                     source=head, ref='', run=run_id, accepted=True)
    state['ready'][number] = dict(head=head, base=base, tree=tree, lint=run_id,
                                  parent=state['generation'], candidate=None)


def replay(number, base, head, tree):
    """Build a linear candidate from Git objects without touching the PR ref."""
    ancestor = git('merge-base', base, head)
    if ancestor == base:
        return []
    lines = git('rev-list', '--reverse', '--parents', '--max-count=129', f'{ancestor}..{head}').splitlines()
    if not 1 <= len(lines) <= 128:
        raise ValueError('expected 1 to 128 commits')
    result: list[str] = []
    previous = ancestor
    for line in lines:
        original, *parents = line.split()
        if parents != [previous]:
            raise ValueError('expected linear PR history')
        # Merge each prefix independently. The last tree must be exactly the
        # one that passed overlap checks and the workflow allowlist.
        merged = git('merge-tree', '--write-tree', base, original)
        if not production.eligible(base, merged) or (original == head and merged != tree):
            raise ValueError('unexpected candidate tree')
        name, email, date = git('show', '-s', '--format=%an%x00%ae%x00%aI', original).split('\0')
        env = dict(os.environ, GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email, GIT_AUTHOR_DATE=date,
                   GIT_COMMITTER_NAME='Eternal Pipeline', GIT_COMMITTER_EMAIL='queue@users.noreply.github.com',
                   GIT_COMMITTER_DATE=date)
        message = subprocess.check_output(['git', 'show', '-s', '--format=format:%B', original])
        # Give identical patches from different PRs distinct receipt keys.
        if original == head:
            message = subprocess.check_output(
                ['git', 'interpret-trailers', '--if-exists', 'add', '--trailer', f'Reviewed-PR: #{number} at {head}'],
                input=message)
        parent = result[-1] if result else base
        result.append(subprocess.check_output(['git', 'commit-tree', merged, '-p', parent],
                                              input=message, env=env).decode().strip())
        previous = original
    if previous != head:
        raise ValueError('incomplete PR history')
    return result


def prepare(state, pull):
    """Prepare one independent candidate against confirmed main."""
    number, head = str(pull['number']), pull['head']['sha']
    base, generation = state['commit'], state['generation']
    attempt = state['attempts'].get(number, {})
    if (attempt.get('head'), attempt.get('base'), attempt.get('generation')) != (head, base, generation):
        attempt = {}
    elif attempt.get('conflict'):
        return  # Both inputs are immutable until the PR or main changes.
    elif not attempt.get('ref', '').startswith('ci/rebuild/') and attempt.get('ref') != '':
        attempt = {}
    ready = state['ready'].get(number)
    if ready and attempt and ready['head'] == head:
        try:
            integration.admit(state, number, head, base, attempt['tree'])
            if ready['candidate']:
                integration.check_artifact(ready['candidate'])
            return
        except ValueError:
            attempt = {}
    state['ready'].pop(number, None)
    if not attempt:
        old = state['attempts'].pop(number, {})
        statuses = github.api(f'commits/{head}/status')['statuses']
        rpm = next((s['state'] for s in statuses if s['context'] == 'RPM transaction'), None)
        if rpm != 'success':
            return
        # GitHub's refs/pull/N/merge may still name a much older main commit.
        # Fetch only the head. Do not check out or execute the proposed tree.
        git('fetch', '--no-tags', 'origin', f'refs/pull/{number}/head')
        if git('rev-parse', 'FETCH_HEAD') != head:
            raise ValueError('pull request head changed during preparation')
        try:
            check_overlap(Path.cwd(), base, head)
            tree = git('merge-tree', '--write-tree', base, head)
        except (ValueError, subprocess.CalledProcessError) as error:
            if isinstance(error, subprocess.CalledProcessError) and error.returncode != 1:
                raise
            state['attempts'][number] = dict(head=head, base=base, generation=generation,
                                             conflict=True, blocked='Rebase conflicting changes')
            return
        if not production.eligible(base, tree):
            return prepare_infrastructure(state, number, head, tree, statuses)
        if tree == state['tree']:
            state['attempts'][number] = dict(head=head, base=base, generation=generation,
                                             conflict=True, blocked='Change already present')
            return
        landing = replay(number, base, head, tree)
        source = landing[-1] if landing else git(
            '-c', 'user.name=Queue preparation', '-c', 'user.email=queue@users.noreply.github.com',
            'commit-tree', tree, '-p', base, '-p', head, '-m', f'Prepare #{number} on {generation}')
        revision = production.tool_revision(base, tree)
        if revision:
            verify_upstream(revision)
        ref = f'ci/rebuild/{number}/{base}/{source}/{head}'
        target = 'refs/heads/' + ref
        remote = git('ls-remote', 'origin', target).split()
        observed = remote[0] if remote else ''
        git('push', f'--force-with-lease={target}:{observed}', 'origin', f'{source}:{target}')
        attempt = dict(ref=ref, source=source, tree=tree, count=0, sent=0, base=base, head=head,
                       generation=generation)
        if landing:
            attempt['landing'] = landing
        if revision:
            attempt['rpmx'] = revision
        # Only transport bytes from this PR. CI rechecks the locks on the new base.
        if old.get('head') == head and old.get('accepted') and old.get('ref', '').startswith('ci/rebuild/'):
            attempt['previous'] = {key: old[key] for key in ('ref', 'source', 'tree')}
        state['attempts'][number] = attempt
    ref = attempt['ref']
    try:
        result = verified_result(attempt, state) if attempt.get('run') else None
    except ValueError as error:
        # An invalid completed run must not occupy a slot or bypass bounded retries.
        attempt['blocked'] = str(error)
        result = None
    if result:
        attempt.pop('previous', None)
        attempt.pop('blocked', None)
        attempt['accepted'] = True
        state['ready'][number] = dict(head=head, base=base, tree=attempt['tree'], lint=attempt['run'],
                                      parent=generation, **result)
        if attempt.get('landing'):
            state['ready'][number]['landing'] = attempt['landing']
        return
    if time.time() - attempt['sent'] < 3600:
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


def report(number, attempt, ready):
    """Expose readiness on the PR. Only the saved admission authorizes a merge."""
    status = 'success' if ready else 'failure' if attempt.get('blocked') else 'pending'
    run = attempt.get('run')
    if attempt.get('reported') == [status, run]:
        return
    label = {'success': 'Ready', 'failure': 'Preparation failed', 'pending': 'Preparing'}[status]
    if attempt.get('conflict'):
        label = attempt['blocked']
    target = f'actions/runs/{run}' if run else f'pull/{number}'
    github.api(f"statuses/{attempt['head']}", {
        'context': f'RPM candidate / #{number}', 'state': status,
        'description': f"{label} against main {attempt['base'][:10]}",
        'target_url': f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/{target}"})
    attempt['reported'] = [status, run]


def queue_order():
    """Use GitHub's order only to allocate spare capacity, never to authorize a merge."""
    try:
        owner, repo = os.environ['GITHUB_REPOSITORY'].split('/')
        order: dict[int, int] = {}
        after = None
        seen = set()
        while True:
            result = graphql("""query($owner:String!, $repo:String!, $after:String) {
              repository(owner:$owner, name:$repo) {
                mergeQueue(branch:"main") { entries(first:100, after:$after) {
                  nodes { pullRequest { number } }
                  pageInfo { hasNextPage endCursor }
                } }
              }
            }""", owner=owner, repo=repo, after=after, timeout=10)
            queue = result['repository']['mergeQueue']
            if not queue:
                return {}
            entries = queue['entries']
            for entry in entries['nodes']:
                order.setdefault(entry['pullRequest']['number'], len(order))
            page = entries['pageInfo']
            if not page['hasNextPage']:
                return order
            after = page['endCursor']
            if not after or after in seen:
                raise ValueError('Invalid merge queue cursor')
            seen.add(after)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f'::warning::Queue order unavailable, using open PR order: {error}')
    return {}


def close_landed(number, head):
    pull = github.api(f'pulls/{number}')
    if (pull['state'] == 'open' and pull['base']['ref'] == 'main' and pull['head']['sha'] == head
            and pull['head']['repo']['full_name'] == os.environ['GITHUB_REPOSITORY']):
        graphql("""mutation($id:ID!) { closePullRequest(input:{pullRequestId:$id}) {
          pullRequest { closed } } }""", id=pull['node_id'])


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
    if size:
        state = production.advance(record['state'], main, os.environ['ROLLING_URL'], merged)
        if state is None:
            return
    else:
        state = integration.confirm(record['state'], main, merged)
    confirmed = state != record['state']
    if confirmed:
        landed = [(number, item['head']) for number, item in record['state']['ready'].items()
                  if item.get('landing') and item['landing'][-1] == main]
        record = save_progress(record, state)
        # Only close after publication and durable confirmation. A new head
        # belongs to the author and must stay open for a separate review.
        for number, head in landed:
            close_landed(number, head)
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
                record = save_progress(record, state)
        except subprocess.CalledProcessError as error:
            print(f'::warning::Staging dispatch will retry on the next reconciliation: {error}')
    pulls: list[dict] = []
    while True:
        page = github.api(f'pulls?state=open&base=main&sort=created&direction=desc&per_page=100&page={len(pulls) // 100 + 1}')
        pulls.extend(page)
        if len(page) < 100:
            break
    # A PR can disappear from the open list just before Release reads its admission.
    if size and github.api('git/ref/heads/main')['object']['sha'] != main:
        return
    # Retire legacy queue recovery records without changing GitHub queue intent.
    state.pop('rebuilds', None)
    eligible = [p for p in pulls if not p['draft']
                and (p['head']['repo'] or {}).get('full_name') == os.environ['GITHUB_REPOSITORY']]
    for number in set(state['attempts']) - {str(p['number']) for p in eligible}:
        state['attempts'].pop(number)
        state['ready'].pop(number, None)

    # Finish current preparations first. A slow PR never blocks verification of another.
    def running(pull):
        number = str(pull['number'])
        attempt = state['attempts'].get(number, {})
        # Expired ready candidates need a new slot like any other replacement.
        return (number not in state['ready'] and attempt.get('run') is not None
                and attempt.get('base') == main and attempt.get('generation') == state['generation']
                and attempt.get('head') == pull['head']['sha'] and not attempt.get('blocked')
                and attempt.get('ref', '').startswith('ci/rebuild/'))

    def scheduled():
        waiting = []
        for pull in eligible:
            if running(pull):
                yield pull
            else:
                waiting.append(pull)
        if not waiting or (size and slots <= 0):
            return
        order = queue_order() if size else {}
        yield from sorted(waiting, key=lambda p: order.get(p['number'], len(order)))

    slots = size
    for pull in scheduled():
        number = str(pull['number'])
        if size and slots <= 0 and not running(pull):
            break
        try:
            prepare(state, pull)
        except (ValueError, subprocess.CalledProcessError) as error:
            print(f"::warning::PR #{number} cannot be prepared: {error}")
        attempt = state['attempts'].get(number)
        if not attempt or not (attempt.get('run') or attempt.get('conflict')):
            continue
        ready = number in state['ready']
        if not ready and not attempt.get('blocked'):
            slots -= 1
        if state != record['state']:
            record = save_progress(record, state)
        if size:
            try:
                report(number, attempt, ready)
            except subprocess.CalledProcessError as error:
                print(f'::warning::Cannot report candidate for #{number}: {error}')
    if state != record['state']:
        record = save_progress(record, state)
    cleanup(record)


def save_progress(record, state):
    """Persist retired checkpoints with the change that stops referencing them."""
    previous = record['state']
    retired = dict(previous.get('retired', {}))
    retired.update(all_references(previous) - all_references(state))
    for ref, _ in all_references(state):
        retired.pop(ref, None)
    if retired:
        state['retired'] = retired
    else:
        state.pop('retired', None)
    return integration.save(record, state)


def cleanup(record):
    """Reconcile lost replies against the remote before attempting any leased deletion."""
    state = record['state']
    retired = state.get('retired')
    if not retired:
        return
    active = {ref for ref, _ in all_references(state)}
    observed = git('ls-remote', '--heads', 'origin', 'refs/heads/ci/rebuild/*')
    refs = {name: oid for oid, name in (line.split() for line in observed.splitlines())}
    for ref, source in retired.items():
        if ref in active:
            continue
        match = re.fullmatch(r'ci/rebuild/[1-9][0-9]*/[0-9a-f]{40}/([0-9a-f]{40})/[0-9a-f]{40}', ref)
        if not match or match[1] != source:
            print('::warning::Skipping unrecognized retired checkpoint')
            continue
        target = 'refs/heads/' + ref
        if refs.get(target) == source:
            git('push', f'--force-with-lease={target}:{source}', 'origin', ':' + target)
        elif target in refs:
            print('::warning::Skipping a retired checkpoint that changed on origin')
    integration.save(record, {key: value for key, value in state.items() if key != 'retired'})


def all_references(state):
    return references(state['attempts']) | references(state.get('rebuilds', {}))


def references(attempts):
    return {(entry['ref'], entry['source']) for attempt in attempts.values()
            for entry in (attempt, attempt.get('previous')) if entry and entry.get('ref') and entry.get('source')}


if __name__ == '__main__':
    reconcile()
