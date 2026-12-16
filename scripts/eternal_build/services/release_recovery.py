"""Recover an unpublished seed through one manually selected infrastructure PR."""

import json
import os
from pathlib import Path
import re
import tempfile

from eternal_build.adapters import github
from eternal_build.evidence import seed
from eternal_build.services import integration
from eternal_build.services.integration import git


def check_failure(run_id: int, main: str) -> None:
    run = github.api(f'actions/runs/{run_id}')
    if (run['repository']['full_name'] != os.environ['GITHUB_REPOSITORY']
            or run['event'] != 'push' or run['path'] != '.github/workflows/release.yml'
            or run['head_branch'] != 'main' or run['head_sha'] != main or run['conclusion'] != 'failure'):
        raise ValueError('expected a failed Release push for current main')
    jobs = github.api(f'actions/runs/{run_id}/jobs')['jobs']
    steps = {step['name']: step['conclusion'] for job in jobs if job['name'] == 'Repository'
             for step in job['steps']}
    if (steps.get('Prepare accepted release without rebuilding') != 'failure'
            or steps.get('Publish repository') != 'skipped'):
        raise ValueError('recovery requires a preparation failure before publication')


def check_seed(parent: str, main: str, tree: str) -> None:
    git('merge-base', '--is-ancestor', parent, main)
    paths = git('diff', '--no-renames', '--name-only', '-z', parent, main, '--', 'packages',
                '.rpmx-revision').rstrip('\0').split('\0')
    if not all(re.fullmatch(r'packages/[^/]+/.+', path) for path in paths):
        raise ValueError('expected new seed packages')
    names = {path.split('/')[1] for path in paths}
    if (any(f'packages/{name}/package.yaml' not in paths for name in names)
            or git('ls-tree', parent, '--', *(f'packages/{name}' for name in names))
            or set(seed.release_pins(Path.cwd(), main, names)) != names):
        raise ValueError('only new pinned RHEL seeds can be recovered')
    # UBI may rotate signed payloads between the failed release and the repair.
    changed = git('diff', '--no-renames', '--name-only', '-z', main, tree, '--', 'packages', '.rpmx-revision',
                  'profiles', 'rpmx-defaults.yaml', 'rebuild-policy.yaml', 'rebuild-requirements.yaml')
    allowed = {f'packages/{name}/rhel-inputs.json' for name in names}
    if changed and (set(changed.rstrip('\0').split('\0')) - allowed
                    or set(seed.release_pins(Path.cwd(), tree, names)) != names):
        raise ValueError('recovery PR must preserve recipes and profiles and retain valid seed pins')


def baseline(state, main: str) -> str:
    parent = state['commit']
    if (state['unpublished'] or parent == main or state['published']['commit'] != parent
            or integration.published(os.environ['ROLLING_URL']) != state['published']):
        raise ValueError('recovery requires the confirmed rolling generation')
    return parent


def marker(number, main, head):
    return f'release-recovery-{number}-{main}-{head}'


def authorize(number: int, failed: int, main: str, head: str) -> None:
    pull = github.api(f'pulls/{number}')
    if (os.environ['GITHUB_EVENT_NAME'] != 'workflow_dispatch' or pull['state'] != 'open' or pull['draft']
            or pull['base']['ref'] != 'main' or pull['head']['sha'] != head
            or pull['head']['repo']['full_name'] != os.environ['GITHUB_REPOSITORY']
            or os.environ['GITHUB_REF'] != 'refs/heads/' + pull['head']['ref']):
        raise ValueError('dispatch CI on the open recovery PR branch')
    git('merge-base', '--is-ancestor', main, head)
    check_failure(failed, main)
    parent = baseline(integration.read()['state'], main)
    check_seed(parent, main, head)
    Path('recovery.json').write_text(json.dumps(dict(parent=parent, failed=failed)))
    github.outputs({'base': parent, 'recovery': marker(number, main, head)})


def authorized(parent: str, ref: str, tree: str, head: str | None = None) -> bool:
    """Bind admission and post-merge release discovery to the same successful dispatch."""
    match = re.fullmatch(r'gh-readonly-queue/main/pr-([1-9][0-9]*)-([0-9a-f]{40})', ref)
    if not match:
        return False
    number, main = match.groups()
    pull = github.api(f'pulls/{number}')
    if (pull['base']['ref'] != 'main' or pull['head']['repo']['full_name'] != os.environ['GITHUB_REPOSITORY']
            or (head and pull['head']['sha'] != head) or (not head and not pull['merged'])):
        return False
    head = pull['head']['sha']
    name = marker(number, main, head)
    artifacts = github.api(f'actions/artifacts?name={name}&per_page=100')['artifacts']
    for artifact in artifacts:
        if artifact['expired'] or artifact['name'] != name:
            continue
        run_id = artifact['workflow_run']['id']
        run = github.api(f'actions/runs/{run_id}')
        if (run['event'] != 'workflow_dispatch' or run['path'] != '.github/workflows/ci.yml'
                or run['repository']['full_name'] != os.environ['GITHUB_REPOSITORY']
                or run['head_sha'] != head or run['head_branch'] != pull['head']['ref']
                or run['conclusion'] != 'success'):
            continue
        with tempfile.TemporaryDirectory() as directory:
            github.download(run_id, name, Path(directory))
            record = json.loads((Path(directory) / 'recovery.json').read_bytes())
        if record['parent'] != parent or github.api(f'commits/{head}')['commit']['tree']['sha'] != tree:
            continue
        check_failure(int(record['failed']), main)
        check_seed(parent, main, tree)
        return True
    return False
