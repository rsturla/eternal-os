"""Admission and confirmation for the single-PR rebase queue."""

import hashlib
import json
import os
from pathlib import Path
import subprocess

from eternal_build.adapters import github, repository
from eternal_build.evidence.generation import authenticate, canonical


def git(*args):
    return subprocess.check_output(['git', *args], text=True).strip()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read():
    return repository.read_remote(os.environ['INTEGRATION_URL'], json.load)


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
                published=pin, snapshot=None, lag=0, ready={}, attempts={})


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
            if not merged(number, admission, commit):
                continue
            state = dict(state, commit=commit, tree=tree, ready={}, attempts={})
            if admission['candidate']:
                state.update(parent=state['generation'], generation=admission['candidate']['digest'],
                             snapshot=dict(admission['candidate'], commit=commit), lag=state['lag'] + 1)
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


def bootstrap():
    record = read()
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


if __name__ == '__main__':
    bootstrap()
