"""Synchronize queue preparation with the protected main Release workflow."""

import json
import os
from pathlib import Path
import subprocess
import tempfile

from eternal_build.adapters import github, repository
from eternal_build.planner import acceptance
from eternal_build.services import integration, refresh
from eternal_build.services.integration import git


def eligible(base, tree):
    return not git('diff', '--no-renames', '--name-only', '-z', base, tree, '--',
                   ':(exclude)packages/**', ':(exclude,glob)docs/**/*.md', ':(exclude)README.md')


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


def inventory(packages):
    """Compare exact RPM bytes even when publication rewrites repository metadata."""
    return integration.digest(integration.canonical({
        arch: sorted((rpm['name'], rpm['source'], rpm.get('checksum') or 'sha256:' + rpm['sha256'])
                     for rpm in records) for arch, records in packages.items()
    }))


def predicted_inventory(accepted):
    return inventory({arch: acceptance.inventory(accepted, arch) for arch in accepted['arches']})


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
    attempts = {}
    if eligible(base, tree):
        confirmed = integration.confirm(state, main, merged)
        pending = confirmed['unpublished']
        if bool(pending) != bool(pin):
            raise ValueError('release does not match the prepared selection')
        source = pending[0]['source'] if pending else None
        # A rebase changes commit IDs. Preserve the suffix only if publication
        # kept the exact bytes in the predicted parent, including retained RPMs.
        if not pending or (pin.get('inventory') and pin['inventory'] == pending[0].get('inventory')):
            attempts = {n: a.copy() for n, a in state['attempts'].items() if a.get('future')}
            for attempt in attempts.values():
                if pending and attempt['generation'] == pending[0]['digest']:
                    attempt['generation'] = pin['rolling']['manifest']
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
    return dict(state, commit=main, tree=tree, ready={}, attempts=attempts, published=published,
                generation=published['manifest'], parent=state['generation'])


def window(pulls, size, state):
    """Spend runners on the front of the queue before other open PRs."""
    owner, repo = os.environ['GITHUB_REPOSITORY'].split('/')
    query = '''query($owner:String!, $repo:String!) {
      repository(owner:$owner, name:$repo) {
        mergeQueue(branch:"main") { entries(first:100) { pageInfo { hasNextPage } nodes { pullRequest { number } } } }
      }
    }'''
    result = json.loads(subprocess.check_output([
        'gh', 'api', 'graphql', '-f', 'query=' + query, '-f', 'owner=' + owner,
        '-f', 'repo=' + repo]))
    page = result['data']['repository']['mergeQueue']['entries']
    entries = page['nodes']
    order = {entry['pullRequest']['number']: i for i, entry in enumerate(entries)}
    candidates = [p for p in pulls if not p['draft']
                  and (p['head']['repo'] or {}).get('full_name') == os.environ['GITHUB_REPOSITORY']]
    queued = [dict(p, position=order[p['number']]) for p in candidates if order.get(p['number'], size) < size]
    queued.sort(key=lambda p: p['position'])
    if page.get('pageInfo', {}).get('hasNextPage'):
        return queued
    waiting = [dict(p, position=None, preflight=True) for p in candidates if p['number'] not in order]
    # Finish in-flight work before starting more. Recovered entries have their
    # own lane so a full prediction window cannot prevent their return.
    waiting.sort(key=lambda p: str(p['number']) not in state['attempts'])
    return queued + waiting


if __name__ == '__main__':
    # Hash local output, never the CDN, when the publisher issues its receipt.
    result = {}
    if os.environ['SKIP'] != 'true':
        rolling = integration.published(Path('site/rolling').resolve().as_uri())
        result = dict(commit=git('rev-parse', 'HEAD'), tree=git('rev-parse', 'HEAD^{tree}'),
                      source=os.environ['SOURCE_SHA'], rolling=rolling,
                      inventory=inventory({arch: repository.baseline_packages(Path('site/rolling') / arch)
                                           for arch in rolling['indexes']}))
    Path('pin.json').write_text(json.dumps(result))
