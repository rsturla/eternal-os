"""Admission and confirmation for the single-PR rebase queue."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import urllib.error

from eternal_build.adapters import github, repository
from eternal_build.evidence.generation import authenticate, canonical


def git(*args):
    return subprocess.check_output(['git', *args], text=True).strip()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read():
    record = repository.read_remote(os.environ['INTEGRATION_URL'], json.load)
    state = record['state']
    if state and 'unpublished' not in state:
        # The original staging record kept just the latest snapshot.
        snapshot = state.pop('snapshot')
        if state.pop('lag') != int(snapshot is not None):
            raise ValueError('cannot reconstruct missing publication history')
        state['unpublished'] = [snapshot] if snapshot else []
    return record


def save(record, state):
    body = canonical({'version': record['version'], 'state': state})
    return github.coordinator_post(os.environ['INTEGRATION_URL'], 'urn:eternal:integration:' + digest(body), body)


def published(url):
    raw = repository.read_remote(url + '/build-state.json', lambda f: f.read())
    manifest = json.loads(raw)
    authenticate(url, manifest)
    indexes = {arch: repository.read_remote(f'{url}/{arch}/repodata/repomd.xml', lambda f: digest(f.read()))
               for arch in ('x86_64', 'aarch64')}
    return dict(commit=manifest['commit'], tree=manifest['tree'], manifest=digest(raw), indexes=indexes)


def seed(pin, actual, main):
    if pin != actual or main != pin['commit'] or git('rev-parse', main + '^{tree}') != pin['tree']:
        raise ValueError('initial generation must match the pinned manifest, indexes and main tree')
    return dict(commit=main, tree=pin['tree'], parent=None, generation=pin['manifest'],
                published=pin, unpublished=[], ready={}, attempts={})


def confirm(state, main, merged):
    """Walk first parents to recover missed pushes, including multi-commit rebases."""
    if main == state['commit']:
        return state
    git('merge-base', '--is-ancestor', state['commit'], main)
    history = git('rev-list', '--first-parent', '--reverse', f"{state['commit']}..{main}").splitlines()
    if not history or git('rev-parse', history[0] + '^1') != state['commit']:
        raise ValueError('divergent main history')
    for commit in history:
        tree = git('rev-parse', commit + '^{tree}')
        for number, admission in state['ready'].items():
            if admission['base'] != state['commit'] or admission['tree'] != tree:
                continue
            admit(state, number, admission['head'], state['commit'], tree)
            if not merged(number, admission, commit):
                continue
            state = dict(state, commit=commit, tree=tree, ready={}, attempts={})
            if admission['candidate']:
                snapshot = dict(admission['candidate'], commit=commit, tree=tree, parent=state['generation'])
                state.update(parent=state['generation'], generation=snapshot['digest'],
                             unpublished=[*state['unpublished'], snapshot])
            break
    if main != state['commit']:
        raise ValueError('unknown main tree; no confirmed queue admission')
    return state


def admit(state, number, head, base, tree):
    admission = state['ready'].get(str(number))
    if not admission or state['commit'] != base or (
            admission['head'], admission['base'], admission['tree'], admission['parent']) != (
                head, base, tree, state['generation']):
        raise ValueError('stale admission; the combined tree must finish preparation')
    return admission


def check_artifact(candidate):
    artifact = github.api(f"actions/artifacts/{candidate['id']}")
    if (artifact['expired'] or artifact['name'] != 'release-candidate'
            or artifact['workflow_run']['id'] != candidate['run']
            or artifact['digest'] != candidate['digest']):
        raise ValueError('accepted evidence expired or changed')
    inputs = github.api(f"actions/runs/{candidate['inputs']}/artifacts?name=acceptance-inputs")['artifacts']
    if len(inputs) != 1 or inputs[0]['expired'] or inputs[0]['digest'] != candidate['pool']:
        raise ValueError('sealed repository expired or changed')


def bootstrap():
    # A new route may take a few seconds to reach the runner's edge.
    for retry in range(6):
        try:
            record = read()
            break
        except urllib.error.HTTPError as error:
            if error.code != 404 or retry == 5:
                raise
            time.sleep(5)
    pin = json.loads(Path('services/coordinator/staging.json').read_text())
    if not record['version']:
        main = github.api('git/ref/heads/main')['object']['sha']
        state = seed(pin, published(os.environ['ROLLING_URL']), main)
        record = save(record, state)
    try:
        save({'version': record['version'] - 1}, record['state'])
    except ValueError as error:
        if 'HTTP 409 ' not in str(error):
            raise
    else:
        raise ValueError('coordinator accepted a stale writer')
    if read() != record or record['state']['published'] != pin:
        raise ValueError('staging integration record differs from the pin')
    print('Verified staging integration at', record['state']['commit'])


def preparation_parent(state, base):
    """A speculative ref can read only the parent assigned by the controller."""
    commit = git('rev-parse', base)
    ref = os.getenv('GITHUB_REF_NAME', '')
    if state and ref.startswith('ci/prepare/'):
        attempt = state['attempts'].get(ref.split('/')[2], {})
        if attempt.get('ref') == ref and attempt.get('base') == commit:
            snapshot = attempt.get('snapshot')
            if snapshot:
                return dict(state, commit=commit, unpublished=[snapshot])
            if attempt['generation'] == state['generation']:
                return dict(state, commit=commit)
    if not state or state['commit'] != commit:
        raise ValueError('integration has not confirmed the requested base')
    return state


def baseline(url, base, destination):
    """Resolve only the confirmed parent. Never consult rolling during publisher lag."""
    from eternal_build.adapters import repodata
    from eternal_build.services.publication import publication_state
    from eternal_build.adapters.storage import load_state

    state = preparation_parent(read()['state'], base)
    if not state['unpublished']:
        pin = state['published']
        raw = repository.read_remote(url + '/build-state.json', lambda f: f.read())
        if digest(raw) != pin['manifest']:
            raise ValueError('rolling manifest changed since confirmation')
        manifest = json.loads(raw)
        authenticate(url, manifest)
        return manifest, url, pin['indexes']

    snapshot = state['unpublished'][-1]
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        inputs = github.api(f"actions/runs/{snapshot['inputs']}/artifacts?name=acceptance-inputs")['artifacts']
        if len(inputs) != 1 or inputs[0]['digest'] != snapshot['pool']:
            raise ValueError('sealed repository digest changed')
        github.download(snapshot['inputs'], 'acceptance-inputs', directory, {snapshot['inputs']: inputs})
        path = directory / 'transaction/state.json'
        if repository.digest(path) != snapshot['state']:
            raise ValueError('snapshot differs from the accepted transaction')
        accepted = load_state(path)
        for arch, expected in accepted['repositories'].items():
            index = directory / 'repository' / arch / 'repodata/repomd.xml'
            if repository.digest(index) != expected:
                raise ValueError('incorrect snapshot index')
            repodata.verify(index)
        shutil.move(directory / 'repository', destination)
    return dict(publication_state(accepted), commit=snapshot['commit']), destination.resolve().as_uri(), {}


def lint_run(state, base, tree):
    """The exact Git tree includes lint inputs, scripts and the workflow itself."""
    if state and state['commit'] == base:
        for ready in state['ready'].values():
            if ready['base'] == base and ready['tree'] == tree and ready['parent'] == state['generation']:
                return ready.get('lint')
    return None


def wait_for_admission(number, head, base, tree):
    """Leave intent, approvals, cancellation and queue ordering entirely with GitHub."""
    from eternal_build.services import queue_rebuild
    deadline = time.monotonic() + 45 * 60
    entry = None
    while True:
        state = read()['state']
        if state and state['commit'] == base and state['ready'].get(str(number), {}).get('head') == head:
            return admit(state, number, head, base, tree)
        preparation = (state or {}).get('attempts', {}).get(str(number), {})
        if (state and state['commit'] == base and preparation.get('head') == head
                and preparation.get('base_tree') == state['tree'] and preparation.get('tree') == tree
                and not preparation.get('future')
                and preparation.get('generation') == state['generation'] and preparation.get('blocked')):
            raise ValueError(preparation['blocked'])
        remaining = deadline - time.monotonic()
        if remaining <= 0 or github.api('git/ref/heads/main')['object']['sha'] != base:
            raise ValueError('no current preparation for this merge group')
        owner, repo = os.environ['GITHUB_REPOSITORY'].split('/')
        result = queue_rebuild.graphql('''query($owner:String!, $repo:String!, $number:Int!) {
          repository(owner:$owner, name:$repo) {
            pullRequest(number:$number) { headRefOid mergeQueueEntry { id } }
          }
        }''', owner=owner, repo=repo, number=int(number))
        pull = result['repository']['pullRequest']
        current = (pull.get('mergeQueueEntry') or {}).get('id') if pull else None
        if not current or pull['headRefOid'] != head or (entry and current != entry):
            raise ValueError('merge queue entry withdrawn or replaced')
        entry = current
        time.sleep(min(15, remaining))


if __name__ == '__main__':
    bootstrap()
