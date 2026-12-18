"""Synchronize queue preparation with the protected main Release workflow."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from eternal_build.adapters import github
from eternal_build.services import integration, refresh
from eternal_build.services.integration import git


def tool_revision(base, tree):
    """Read a changed tool pin as data, without checking out the proposal."""
    if not git('diff', '--no-renames', '--name-only', base, tree, '--', '.rpmx-revision'):
        return None
    entry = git('ls-tree', tree, '--', '.rpmx-revision')
    if not entry.startswith('100644 blob '):
        raise ValueError('expected a regular rpmx pin')
    pin = subprocess.check_output(['git', 'show', tree + ':.rpmx-revision'])
    if not re.fullmatch(rb'[0-9a-f]{40}\n?', pin):
        raise ValueError('invalid rpmx pin')
    return pin.decode().strip()


def eligible(base, tree):
    # Both Worker services have their own PR tests. The preparation
    # workflow does not execute them or deploy them. Keep deployment settings,
    # workflow definitions and scripts that run CI outside this allowlist.
    return not git('diff', '--no-renames', '--name-only', '-z', base, tree, '--',
                   ':(exclude).rpmx-revision', ':(exclude)packages/**', ':(exclude)services/pipeline/**',
                   ':(exclude)services/coordinator/src/**', ':(exclude)services/coordinator/test/**',
                   ':(exclude,glob)docs/**/*.md', ':(exclude)README.md')


def direct_infrastructure(state, commit, tree):
    """Release only the exact empty admission. The caller still checks the writer receipt."""
    return any(a['head'] == commit and a['tree'] == tree and a['base'] == state['commit']
               and a['parent'] == state['generation'] and a['candidate'] is None
               for a in state['ready'].values()) and not git(
                   'diff', '--no-renames', '--name-only', '-z', state['commit'], tree, '--', 'packages', '.rpmx-revision')


def initial(pin, url, main):
    """Allow an explicitly pinned main tip ahead of rolling only for non-build changes."""
    if pin['main'] != main:
        raise ValueError('main moved since the production pin was created')
    actual = integration.published(url)
    state = integration.seed(pin['rolling'], actual, actual['commit'])
    if not refresh.covers(Path.cwd(), actual['commit'], main):
        raise ValueError('rolling does not cover main')
    return dict(state, commit=main, tree=git('rev-parse', main + '^{tree}'))


def receipt(commit):
    """Only trust the publisher's local hashes from a successful main push."""
    runs = github.api(f'actions/workflows/release.yml/runs?event=push&branch=main&head_sha={commit}')['workflow_runs']
    for run in runs:
        if (run['path'] != '.github/workflows/release.yml' or run['head_branch'] != 'main'
                or run['head_sha'] != commit or run['event'] != 'push' or run['conclusion'] != 'success'
                or run['repository']['full_name'] != os.environ['GITHUB_REPOSITORY']):
            continue
        with tempfile.TemporaryDirectory() as tmp:
            github.download(run['id'], 'rolling-pin', Path(tmp))
            return json.loads((Path(tmp) / 'pin.json').read_bytes())
    return None


def advance(state, main, url, merged):
    """Hold the next admission until the previous Release has finished."""
    if state['commit'] == main:
        return state
    pin = receipt(main)
    if pin is None:
        print('Waiting for a successful Release on', main)
        return None
    tree = git('rev-parse', main + '^{tree}')
    base = state['commit']
    git('merge-base', '--is-ancestor', base, main)
    if eligible(base, tree) or direct_infrastructure(state, main, tree):
        confirmed = integration.confirm(state, main, merged)
        pending = confirmed['unpublished']
        if bool(pending) != bool(pin):
            raise ValueError('release does not match the prepared selection')
        source = pending[0]['source'] if pending else None
    else:
        # Infrastructure uses the original queue planner. Bind the queue marker
        # to the exact previous main, including for multi-commit rebases.
        group = github.queued_source(tree, base)
        if not group:
            raise ValueError('missing infrastructure queue marker for this base')
        source = group
    if pin:
        if (pin['commit'] != main or pin['tree'] != tree or pin['source'] != source
                or pin['rolling'] != integration.published(url)
                or pin['rolling']['commit'] != main or pin['rolling']['tree'] != tree):
            raise ValueError('rolling differs from the accepted release')
        published = pin['rolling']
    else:
        if not refresh.covers(Path.cwd(), base, main):
            raise ValueError('release skipped a package change')
        published = state['published']
    return dict(state, commit=main, tree=tree, ready={}, published=published,
                generation=published['manifest'], parent=state['generation'])


if __name__ == '__main__':
    # Hash local output, never the CDN, when the publisher issues its receipt.
    result = {}
    if os.environ['SKIP'] != 'true':
        rolling = integration.published(Path('site/rolling').resolve().as_uri())
        result = dict(commit=git('rev-parse', 'HEAD'), tree=git('rev-parse', 'HEAD^{tree}'),
                      source=os.environ['SOURCE_SHA'], rolling=rolling)
    Path('pin.json').write_text(json.dumps(result))
