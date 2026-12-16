"""GitHub transport for immutable transaction snapshots and wave artifacts.

Dependency decisions and RPM validation belong to build-transaction.py and
package-artifacts.py. This adapter only moves their files, dispatches workers,
and reports the transaction status on its source commit.
"""

import hashlib
import html
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from eternal_build.adapters.storage import load_state, read_json, write
from eternal_build.domain.state import IncompatibleState
from eternal_build.planner.inputs import CHECKPOINT_INPUTS, check_group, check_overlap


def api(path, body=None, binary=False):
    command = ['gh', 'api', '-H', 'X-GitHub-Api-Version: 2026-03-10',
               f'repos/{os.environ["GITHUB_REPOSITORY"]}/{path}']
    if body is not None:
        command += ['--method', 'POST', '--input', '-']
    result = subprocess.check_output(command, input=json.dumps(body).encode() if body is not None else None)
    return result if binary else json.loads(result or b'null')


def download(run, name, destination, indexes=None):
    """Verify the archive digest and reject paths outside its destination."""
    indexes = {} if indexes is None else indexes
    run = int(run)
    if run not in indexes:
        indexes[run] = []
        page = 1
        while True:
            batch = api(f'actions/runs/{run}/artifacts?per_page=100&page={page}')['artifacts']
            indexes[run].extend(batch)
            if len(batch) < 100:
                break
            page += 1
    matches = [item for item in indexes[run] if item['name'] == name and not item['expired']]
    if len(matches) != 1:
        raise ValueError(f'expected one live artifact {name} in run {run}')
    record = matches[0]
    archive = api(f'actions/artifacts/{record["id"]}/zip', binary=True)
    if record.get('digest') != 'sha256:' + hashlib.sha256(archive).hexdigest():
        raise ValueError(f'artifact archive checksum mismatch: {name}')
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(archive)) as source:
        for entry in source.infolist():
            target = (destination / entry.filename).resolve()
            if (not target.is_relative_to(destination.resolve()) or
                    stat.S_ISLNK(entry.external_attr >> 16)):
                raise ValueError(f'unsafe artifact path: {entry.filename}')
        source.extractall(destination)


def read(directory):
    return (load_state(directory / 'state.json'),
            read_json(directory / 'context.json'))


def save(directory, context):
    write(directory / 'context.json', context)


def outputs(values):
    with open(os.environ['GITHUB_OUTPUT'], 'a') as stream:
        for name, value in values.items():
            encoded = value if isinstance(value, str) else json.dumps(value, separators=(',', ':'))
            if '\n' in encoded or '\r' in encoded:
                raise ValueError('workflow outputs must fit on one line')
            stream.write(f'{name}={encoded}\n')


def source_cache(args):
    """Save only pinned source objects. Resolved RPMs share this CAS."""
    import yaml
    recipe = yaml.safe_load(args.recipe.read_text())
    sources = sorted({source['digest'].lower() for source in recipe.get('sources', [])
                      if source.get('kind') in ('archive', 'git')})
    if not sources:
        outputs({'key': ''})
        return
    if not all(re.fullmatch(r'sha512:[a-f0-9]{128}|sha256:[a-f0-9]{64}', value)
               for value in sources):
        raise ValueError('invalid source cache digest')
    outputs({'key': hashlib.sha256('\n'.join(sources).encode()).hexdigest()})
    # Only fixed-format digests can reach the multiline Actions output.
    with open(os.environ['GITHUB_OUTPUT'], 'a') as stream:
        print('paths<<END_SOURCES', file=stream)
        for value in sources:
            print('~/.cache/rpmx/cas/' + value.replace(':', '/'), file=stream)
        print('END_SOURCES', file=stream)


def lint(args):
    from eternal_build.planner.inputs import changed_paths, lint_scope
    from eternal_build.services import integration

    if os.getenv('GITHUB_EVENT_NAME') == 'merge_group' and os.getenv('INTEGRATION_URL'):
        tree = integration.git('rev-parse', 'HEAD^{tree}')
        if run := integration.lint_run(integration.read()['state'], args.base, tree):
            url = f'{os.environ["GITHUB_SERVER_URL"]}/{os.environ["GITHUB_REPOSITORY"]}/actions/runs/{run}'
            summary(f'Lint passed on this tree in [run {run}]({url}).')
            outputs({'scope': 'prepared'})
            return
    scope = lint_scope(changed_paths(args.base))
    summary(f'Lint scope: {scope}')
    outputs({'scope': scope})


def preparing():
    return bool(os.getenv('INTEGRATION_URL') and os.getenv('GITHUB_REF_NAME', '').startswith('ci/rebuild/'))


def preflight(args):
    """Detect an empty selection without downloading a checkpoint or build tools."""
    from eternal_build.evidence import generation, provenance
    from eternal_build.services import refresh
    from eternal_build.planner.inputs import tests_only

    root = Path.cwd()
    selected = json.loads(subprocess.check_output(
        [root / 'scripts/affected.sh', '--json', '--base', args.base]))
    try:
        if selected and not all(tests_only(root, args.base, 'HEAD', p) for p in selected):
            return
        if provenance.load():
            return  # A mandatory repair can select work even on a docs change.
    except ModuleNotFoundError as error:
        if error.name == 'yaml':
            return  # Normal setup installs PyYAML before planning.
        raise

    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    if preparing():
        from eternal_build.services import integration
        state = integration.preparation_parent(integration.read()['state'], args.base)
        if state['unpublished']:
            return
        manifest, _, _ = integration.baseline(args.published, args.base, Path('.work/integrated'))
    elif args.queue:
        subprocess.run(['git', 'merge-base', '--is-ancestor', args.base, head], check=True)
        manifest = refresh.queue_baseline(root, args.published, args.base)
    else:
        try:
            manifest = refresh.repository.read_remote(args.published.rstrip('/') + '/build-state.json', json.load)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return  # Delegate first publication to normal initialisation.
            raise
        generation.authenticate(args.published, manifest)
        if not manifest.get('commit'):
            return
        subprocess.run(['git', 'merge-base', '--is-ancestor', manifest['commit'], args.base], check=True)
    policy_changed = subprocess.check_output(['git', 'diff', '--name-only', args.base, head, '--',
                                              'profiles/eternal.profile.yaml', 'scripts/accept-rpms.py'])
    if policy_changed:
        outputs({'empty': True, 'test_packages': 'all', 'published_commit': manifest['commit']})
        return
    if selected:
        if not all(tests_only(root, manifest['commit'], head, p) for p in selected):
            return
        outputs({'empty': True, 'test_packages': selected, 'published_commit': manifest['commit']})
        summary('Test published RPMs without recompilation: ' + ', '.join(selected))
        return
    outputs({'empty': True})
    summary('No RPM changes. The rolling baseline and rebuild policy were checked.')


def initialise(args):
    state = load_state(args.transaction / 'state.json')
    context = {'root_run': int(os.environ['GITHUB_RUN_ID']), 'runs': {},
               'source_ref': args.ref.removeprefix('refs/heads/'), 'source_sha': state['commit'], 'pr_number': args.pr_number}
    # Follow the transport that started this transaction. PR continuations
    # are workflow_dispatch events too, even on the staging branch.
    context['staging'] = (os.getenv('GITHUB_EVENT_NAME') == 'workflow_dispatch'
                          and os.getenv('GITHUB_REF') == 'refs/heads/build-infrastructure')
    previous = getattr(args, 'previous_context', None)
    if previous:
        restored = read_json(previous)
        context['runs'] = restored['runs']
        if restored.get('acceptance_run'):
            context['acceptance_run'] = restored['acceptance_run']
    save(args.transaction, context)
    describe(args)


def acceptance_run(runs, snapshot, branch):
    # The candidate must also name this snapshot when we download it.
    for run in runs:
        if (run.get('event') == 'workflow_dispatch' and run['conclusion'] == 'success'
                and run['path'] == '.github/workflows/ci.yml' and run['head_sha'] == snapshot['head_sha']
                and run['head_branch'] == branch and run['id'] > snapshot['id']
                and run['repository']['full_name'] == os.environ['GITHUB_REPOSITORY']):
            changed = subprocess.check_output(['git', 'diff', '--name-only', snapshot['head_sha'], 'HEAD',
                                               '--', '.github/workflows/ci.yml', '.github/workflows/_build-wave.yml',
                                               '.github/workflows/_accept-rpm.yml', 'scripts/accept-rpms.py'])
            return None if changed else run['id']
    return None


def restore(args):
    """Find transport artifacts; the shared planner decides what is reusable."""
    if args.output.exists() or args.artifacts.exists():
        raise ValueError('reuse destinations must be new directories')
    if not args.run and args.previous_sha and not re.fullmatch('[0-9a-f]{40}', args.previous_sha):
        raise ValueError('invalid previous commit SHA')
    queue = getattr(args, 'queue', False)
    previous = None
    if preparing():
        from eternal_build.services import integration
        ref = os.environ['GITHUB_REF_NAME']
        state = integration.read()['state']
        attempt = state['attempts'].get(str(args.pr_number), {})
        if attempt.get('ref') != ref or attempt.get('source') != os.environ['GITHUB_SHA']:
            raise ValueError('preparation was superseded before checkpoint restore')
        previous = attempt.get('previous')
        if previous:
            if (not previous['ref'].startswith(f'ci/rebuild/{args.pr_number}/')
                    or previous['ref'].split('/')[-1] != attempt['head']):
                raise ValueError('checkpoint is for another PR or head')
            args.previous_sha = previous['source']
            args.ref = previous['ref']
        else:
            args.previous_sha = attempt['head']
            args.ref = api(f'pulls/{args.pr_number}')['head']['ref']
    if queue:
        if not args.pr_number or not args.previous_sha or args.run:
            raise ValueError('queue restore requires the original PR identity')
        runs = api(f'actions/workflows/ci.yml/runs?head_sha={args.previous_sha}&status=success&per_page=100')['workflow_runs']
    elif args.run:
        runs = [api(f'actions/runs/{args.run}')]
    elif args.previous_sha:
        runs = api(f'actions/runs?head_sha={args.previous_sha}&per_page=100')['workflow_runs']
    else:
        runs = []
    if not queue and not preparing() and not args.run and getattr(args, 'base', None):
        base_sha = subprocess.check_output(['git', 'rev-parse', args.base], text=True).strip()
        for pull in api(f'commits/{base_sha}/pulls'):
            sha = pull['head']['sha']
            runs.extend(api(f'actions/workflows/ci.yml/runs?head_sha={sha}&status=success&per_page=100')['workflow_runs'])
    for run in runs:
        if run['status'] != 'completed' or run.get('path') != '.github/workflows/ci.yml':
            continue
        if run['conclusion'] not in ('success', 'failure', 'cancelled', 'timed_out'):
            continue
        if previous and (run['event'] != 'workflow_dispatch' or run['head_branch'] != previous['ref']
                         or run['head_sha'] != previous['source'] or run['conclusion'] != 'success'
                         or run['repository']['full_name'] != os.environ['GITHUB_REPOSITORY']):
            continue
        if queue and (run['head_sha'] != args.previous_sha or run['conclusion'] != 'success'
                      or run['repository']['full_name'] != os.environ['GITHUB_REPOSITORY']):
            continue
        indexes: dict[int, list[dict]] = {run['id']: []}
        page = 1
        while True:
            batch = api(f'actions/runs/{run["id"]}/artifacts?per_page=100&page={page}')['artifacts']
            indexes[run['id']].extend(batch)
            if len(batch) < 100:
                break
            page += 1
        names = {item['name'] for item in indexes[run['id']] if not item['expired']}
        snapshots = [(int(name.removeprefix('transaction-w')), name) for name in names
                     if re.fullmatch(r'transaction-w[0-9]+', name)]
        # A settled resume skips build workers and uploads its pool with acceptance.
        bundled = 'candidate-pool' not in names and 'acceptance-inputs' in names
        if not snapshots or ('candidate-pool' not in names and not bundled):
            continue
        wave, name = max(snapshots)
        with tempfile.TemporaryDirectory(prefix='eternal-reuse-') as temporary:
            source = Path(temporary) / 'transaction'
            download(run['id'], name, source, indexes)
            try:
                state, context = read(source)
            except IncompatibleState:
                if args.run:
                    raise
                continue
            if previous and state['tree'] != previous['tree']:
                raise ValueError('checkpoint tree differs from its preparation')
            same_pr = (context['source_ref'].removeprefix('refs/heads/') == args.ref.removeprefix('refs/heads/')
                       and context.get('pr_number') == args.pr_number)
            base = getattr(args, 'base', None)
            merged_base = base and state.get('tree') == subprocess.check_output(
                ['git', 'rev-parse', f'{base}^{{tree}}'], text=True).strip()
            settled = (run['conclusion'] == 'success' and state['wave'] == wave
                       and bool(state['builds']) and not state['pending'])
            if (queue or bundled) and not (same_pr and settled):
                continue
            if (state['commit'] != run['head_sha'] or context['source_sha'] != state['commit']
                    or not (same_pr or merged_base)):
                if args.run:
                    raise ValueError('reused artifacts belong to another source or pull request')
                continue
            if state['pending'] or run['conclusion'] != 'success':
                # A start run can contain a copied pool. Only the run that
                # finished this wave can checkpoint it for another transaction.
                completed = (same_pr and args.pr_number is not None and wave > 0
                             and state.get('wave') == wave and state.get('builds')
                             and context['runs'].get(str(wave - 1)) == run['id']
                             and all(0 <= build['wave'] < wave and str(build['wave']) in context['runs']
                                     for build in state['builds'].values()))
                if not completed:
                    if args.run:
                        raise ValueError('incomplete or foreign wave checkpoint')
                    continue
            revalidate = preparing()
            if revalidate:
                if not (settled and same_pr and args.previous_sha == run['head_sha']):
                    continue
            elif not queue and getattr(args, 'published', None):
                from eternal_build.evidence.generation import authenticate
                from eternal_build.adapters.repository import read_remote
                current = read_remote(args.published.rstrip('/') + '/build-state.json', json.load)
                authenticate(args.published, current)
                if current != state.get('published'):
                    # A resume inherits the old baseline. Only a complete build from
                    # this PR can be checked against a freshly planned baseline.
                    if not (base and same_pr and settled and args.pr_number
                            and (args.run or run['head_sha'] == args.previous_sha)):
                        continue
                    revalidate = True
                    print('Rolling advanced. Rechecking the completed PR build against the new baseline.')
            subprocess.run(['git', 'fetch', '--no-tags', 'origin', state['commit']], check=True)
            if not args.run and (changed := subprocess.check_output(
                    ['git', 'diff', '--name-only', state['commit'], 'HEAD', '--', *CHECKPOINT_INPUTS])):
                print('Checkpoint inputs changed:', changed.decode().strip())
                continue
            if bundled:
                acceptance = Path(temporary) / 'acceptance'
                download(run['id'], 'acceptance-inputs', acceptance, indexes)
                # Only restore binaries. Source artifacts come from their original runs.
                for binary in (acceptance / 'pool').glob('binary-w*'):
                    shutil.copytree(binary, args.artifacts / binary.name)
                if not args.artifacts.exists():
                    raise ValueError('missing binary pool in acceptance inputs')
            else:
                download(run['id'], 'candidate-pool', args.artifacts, indexes)
            # Never inherit a previous restore hint from the archive.
            context.pop('acceptance_run', None)
            if settled and same_pr and not args.run:
                accepted = acceptance_run(runs, run, context['source_ref'])
                if accepted:
                    context['acceptance_run'] = [accepted, run['id']]
            save(source, context)
            shutil.copytree(source, args.output)
        outputs({'restored': True, 'revalidate': True} if revalidate else {'restored': True})
        return
    if args.run:
        raise ValueError('requested run has no complete candidate snapshot')
    outputs({'restored': False})


# Remove after #225 publishes the seed from #223 and the coordinator confirms it.
SEED_PARENT = '73f378fbe5221ec7e768eb3744820c206f1ed766'
SEED_MAIN = 'ff7e002f28676d96da06da56512517e5dec5a2c9'
SEED_GROUP = f'gh-readonly-queue/main/pr-225-{SEED_MAIN}'


def seed_repair_tree(tree: str) -> bool:
    """Only the publisher repair may carry the unchanged seed across the failed push."""
    from eternal_build.services.integration import git
    paths = git('diff', '--no-renames', '--name-only', '-z', SEED_MAIN, tree)
    return set(paths.rstrip('\0').split('\0')) == {
        'bootstrap/README.md', 'scripts/eternal_build/adapters/github.py',
        'scripts/eternal_build/evidence/seed.py', 'scripts/eternal_build/services/publication.py',
        'tests/test_rolling_seed.py', 'tests/test_merge_inputs.py',
    }


def queued_source(tree: str, base: str | None = None) -> str | None:
    """Find the queue SHA even after GitHub rebases and deletes its temporary ref."""
    name = f'queued-tree-{tree}'
    markers = api(f'actions/artifacts?name={name}&per_page=100')['artifacts']
    for marker in sorted(markers, key=lambda item: item['id'], reverse=True):
        if marker['expired'] or marker['name'] != name:
            continue
        run = api(f"actions/runs/{marker['workflow_run']['id']}")
        if base and not re.fullmatch(r'gh-readonly-queue/main/pr-[1-9][0-9]*-' + re.escape(base), run['head_branch']):
            # The coordinator still points at the parent of the failed release.
            if not (base == SEED_PARENT and run['head_branch'] == SEED_GROUP and seed_repair_tree(tree)):
                continue
        if (run['event'] == 'merge_group' and run['path'] == '.github/workflows/ci.yml'
                and run['repository']['full_name'] == os.environ['GITHUB_REPOSITORY']
                and api(f"commits/{run['head_sha']}")['commit']['tree']['sha'] == tree):
            return run['head_sha']
    return None


def candidate(args):
    """Locate successful CI evidence for exactly the target tree, including rebases."""
    target = api(f'commits/{args.commit}')['commit']['tree']['sha']
    if not args.run and getattr(args, 'include_queue', False) and os.getenv('INTEGRATION_URL'):
        from eternal_build.services import integration, production
        state = integration.read()['state']
        if (state and not state['unpublished'] and state['commit'] != args.commit
                and not production.eligible(state['commit'], target)):
            if not queued_source(target, state['commit']):
                raise ValueError('missing queue marker for infrastructure change')
            return ordinary_candidate(args, target)
        pending = state['unpublished']
        if pending and pending[0]['commit'] == args.commit:
            candidate = pending[0]
        elif state['commit'] == args.commit and all(item['commit'] != args.commit for item in pending):
            candidate = None
        elif pending:
            raise ValueError('an earlier confirmed generation must publish first')
        else:
            from eternal_build.services.queue import merged
            matches = [a for number, a in state['ready'].items()
                       if a['tree'] == target and merged(number, a, args.commit)]
            if len(matches) != 1:
                raise ValueError('no unique integrated release for the merged tree')
            candidate = matches[0]['candidate']
        if candidate:
            integration.check_artifact(candidate)
            outputs({'run': candidate['run'], 'source_sha': candidate['source'], 'skip': False})
        else:
            outputs({'skip': True})
        return
    return ordinary_candidate(args, target)


def ordinary_candidate(args, target):
    if args.run:
        runs = [api(f'actions/runs/{args.run}')]
        sources = None
    else:
        pulls = ([api(f'pulls/{args.pr_number}')] if args.pr_number
                 else api(f'commits/{args.commit}/pulls'))
        sources = {pull['head']['sha'] for pull in pulls}
        sources.add(args.commit)
        if getattr(args, 'include_queue', False) and (group := queued_source(target)):
            # Never substitute an earlier PR's acceptance for a queued result.
            sources = {group}
        runs = []
        for sha in sorted(sources):
            runs.extend(api(f'actions/workflows/ci.yml/runs?head_sha={sha}&status=success&per_page=100')['workflow_runs'])
    for run in sorted(runs, key=lambda run: run['id'], reverse=True):
        if (run['status'] != 'completed' or run['conclusion'] != 'success'
                or run['path'] != '.github/workflows/ci.yml'
                or run['repository']['full_name'] != os.environ['GITHUB_REPOSITORY']
                or (sources is not None and run['head_sha'] not in sources)):
            continue
        if api(f'commits/{run["head_sha"]}')['commit']['tree']['sha'] != target:
            continue
        artifacts = api(f'actions/runs/{run["id"]}/artifacts?name=release-candidate&per_page=100')['artifacts']
        if any(item['name'] == 'release-candidate' and not item['expired'] for item in artifacts):
            outputs({'run': run['id'], 'source_sha': run['head_sha'], 'skip': False})
            return
    # A successful empty transaction needs no repository publication.
    if not args.run and sources is not None:
        for sha in sorted(sources):
            if api(f'commits/{sha}')['commit']['tree']['sha'] != target:
                continue
            statuses = api(f'commits/{sha}/status')['statuses']
            latest = next((status for status in statuses if status['context'] == 'RPM transaction'), None)
            if latest and latest['state'] == 'success' and latest['description'] == 'No RPM changes':
                outputs({'skip': True})
                return
    raise ValueError('no accepted candidate matches the target tree; refresh PR CI before release')


def check_title(title: str, base: str) -> None:
    script = Path.cwd() / 'scripts/check-commits.sh'
    subprocess.run([script, '--base', base, '--title', title], check=True)


def freshness(args):
    """Validate the PR conflict unit or bind an exact, single-PR queue tree."""
    if not args.pr_number:
        check_overlap(Path.cwd(), args.base, args.commit)
        if (args.base == SEED_MAIN and os.getenv('GITHUB_REF') == 'refs/pull/225/merge'
                and seed_repair_tree(args.commit)):
            outputs({'base': SEED_PARENT})
        return
    pull = api(f'pulls/{args.pr_number}')
    if (pull['state'] != 'open' or pull['base']['ref'] != 'main'
            or pull['head']['repo']['full_name'] != os.environ['GITHUB_REPOSITORY']):
        raise ValueError('queue requires an open, same-repository pull request targeting main')
    head = pull['head']['sha']
    subprocess.run(['git', 'fetch', '--no-tags', 'origin', head], check=True)
    check_group(Path.cwd(), args.base, head, args.commit)
    # Titles can change without a push. Recheck the live title on the group tree.
    check_title(pull['title'], args.base)
    if os.getenv('INTEGRATION_URL'):
        from eternal_build.services import integration, production
        tree = integration.git('rev-parse', args.commit + '^{tree}')
        if production.eligible(args.base, tree):
            match = integration.current_admission(args.pr_number, head, args.base, tree)
            outputs({'prepared': 'accepted' if match['candidate'] else 'empty'})
        else:
            state = integration.read()['state']
            if state['commit'] != args.base:
                if not (args.base == SEED_MAIN and args.pr_number == 225
                        and os.getenv('GITHUB_REF_NAME') == SEED_GROUP
                        and state['commit'] == state['published']['commit'] == SEED_PARENT
                        and not state['unpublished'] and seed_repair_tree(tree)):
                    raise ValueError('wait for the previous release before infrastructure changes')
                # Only RPM planning uses the last published base. check_group above
                # still verifies the live main commit plus this PR alone.
                outputs({'base': SEED_PARENT})
    outputs({'head': head, 'ref': pull['head']['ref'], 'number': args.pr_number})


def import_pr(args):
    """Mirror explicitly reviewed fork code into a branch with dispatch permission."""
    pull = api(f'pulls/{args.number}')
    if pull['state'] != 'open' or pull['base']['repo']['full_name'] != os.environ['GITHUB_REPOSITORY']:
        raise ValueError('pull request must be open and target this repository')
    head = pull['head']
    if head['sha'] != args.sha:
        raise ValueError('pull request moved since review; supply its reviewed SHA')
    if not re.fullmatch('[0-9a-f]{40}', args.sha):
        raise ValueError('invalid reviewed commit SHA')
    # Creating a ref never checks out or runs code from the fork.
    branch = f'codex/reviewed-pr-{args.number}-{args.sha[:12]}'
    api('git/refs', {'ref': 'refs/heads/' + branch, 'sha': args.sha})
    print(f'Reviewed branch: {branch}\nStart: gh workflow run ci.yml --ref {branch} -f pr_number={args.number}')


def summary(text):
    if path := os.getenv('GITHUB_STEP_SUMMARY'):
        with open(path, 'a') as stream:
            print(text, file=stream)


def transaction_summary(state, context):
    """Each run carries the history, so the status link is enough to find the work."""
    if not os.getenv('GITHUB_STEP_SUMMARY'):
        return
    runs = f'{os.environ["GITHUB_SERVER_URL"]}/{os.environ["GITHUB_REPOSITORY"]}/actions/runs'
    links = [f'[Plan]({runs}/{int(context["root_run"])})']
    for wave, run in sorted(context['runs'].items(), key=lambda item: int(item[0])):
        links.append(f'[Wave {int(wave)}]({runs}/{int(run)})')
    reused = state.get('reused_from', {}).get('packages', [])
    rows = ['Requested: ' + ', '.join(state['requested']), 'Reused: ' + (', '.join(reused) or 'none')]
    if reused:
        rows.append('Restored from ' + state['reused_from']['commit'])
    for step in sorted(state.get('closure_history', {}).values(), key=lambda item: item['wave']):
        if step['wave'] < state['wave']:
            for name, plan in step['packages'].items():
                rows.append(f"Wave {step['wave']} · {name}: " + ', '.join(plan.get('reasons', [])))
    for name, reasons in sorted(state['reasons'].items()):
        action = 'Build' if name in state['pending'] else 'Waiting'
        rows.append(f"{action} · {name}: " + ', '.join(reasons))
    if not state['pending'] and state['builds']:
        for arch in state['arches']:
            reused_tests = context.get('accepted', {}).get(arch, [])
            rows.append(f'Acceptance reused ({arch}): ' + (', '.join(reused_tests) or 'none'))
            rows.append(f'Acceptance pending ({arch}): ' + (', '.join(pending_tests(state, context, arch)) or 'none'))
    details = html.escape('\n'.join(rows))
    if len(details) > 60000:
        details = details[:60000] + '\nSee state.json in the transaction checkpoint for the complete plan.'
    summary(f"### RPM transaction · wave {state['wave']}\n\n" + ' · '.join(links)
            + f'\n\n<pre>{details}</pre>\n')


def pending_tests(state, context, arch):
    return sorted(state['builds'].keys() - set(context.get('accepted', {}).get(arch, [])))


def describe(args, *, summarize=True):
    state, context = read(args.transaction)
    checkout = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    if checkout != state['commit'] or context['source_sha'] != state['commit']:
        raise ValueError('worker checkout differs from the transaction source commit')
    if summarize:
        transaction_summary(state, context)
    matrix = []
    for arch in state['arches']:
        packages = pending_tests(state, context, arch)
        runner = 'ubuntu-26.04-arm' if arch == 'aarch64' else 'ubuntu-26.04'
        for start in range(0, len(packages), 4):
            matrix.append(dict(packages=packages[start:start + 4], batch=start // 4, arch=arch, runner=runner))
    outputs({'packages': state['pending'], 'arches': state['arches'], 'wave': state['wave'],
             'matrix': {'include': matrix}, 'needs_tests': bool(matrix),
             'empty': not state['pending'] and not state['builds']})


def sources(args):
    state, context = read(args.transaction)
    indexes: dict[int, list[dict]] = {}
    for package, build in state['builds'].items():
        wave = build['wave']
        run = context['runs'][str(wave)]
        name = f'source-w{wave}-{package}'
        download(run, name, args.artifacts / name, indexes=indexes)

    if state.get('repositories'):
        # The checkpoint carries metadata only. Workers fetch the selected
        # native RPMs from their original, immutable build artifacts.
        work = args.transaction / 'tests'
        for arch in state['arches']:
            shutil.copytree(args.transaction.parent / 'repository' / arch / 'repodata',
                            work / 'repository' / arch / 'repodata')
        for package, build in state['builds'].items():
            name = f"source-w{build['wave']}-{package}"
            directory = work / 'pool' / name
            directory.mkdir(parents=True)
            for file in ('manifest.json', 'test-profile.yaml'):
                shutil.copyfile(args.artifacts / name / file, directory / file)

    if 'acceptance_run' in context:
        from eternal_build.services import acceptance

        run, snapshot = context.pop('acceptance_run')
        items = api(f'actions/runs/{run}/artifacts?name=release-candidate')['artifacts']
        if len(items) != 1 or items[0]['expired']:
            return
        with tempfile.TemporaryDirectory() as directory:
            candidate = Path(directory)
            download(run, 'release-candidate', candidate, {run: items})
            if read_json(candidate / 'candidate.json').get('inputs') != snapshot:
                return
            context['accepted'] = acceptance.reuse(state, args.artifacts, candidate, run)
            save(args.transaction, context)


def test_inputs(args):
    from eternal_build.adapters.repository import checked_binaries
    from eternal_build.planner.acceptance import candidates

    state, context = read(args.transaction)
    work = args.transaction / 'tests'
    indexes: dict[int, list[dict]] = {}
    for package in candidates(state, args.arch, args.packages):
        build = state['builds'][package]
        wave = build['wave']
        name = f'binary-w{wave}-{package}-{args.arch}'
        directory = work / 'pool' / name
        download(context['runs'][str(wave)], name, directory, indexes)
        source = directory / package / args.arch
        record = checked_binaries(source, package, args.arch)
        if record['binaries'] != {r['file']: r['sha256'] for r in build['targets'][args.arch]['rpms']}:
            raise ValueError('downloaded RPMs differ from the sealed transaction')
        for filename in record['binaries']:
            os.link(source / filename, work / 'repository' / args.arch / filename)


def record(args):
    state, context = read(args.transaction)
    # advance has succeeded; its preceding generation was built in this run.
    context['runs'][str(state['wave'] - 1)] = int(os.environ['GITHUB_RUN_ID'])
    save(args.transaction, context)
    describe(args, summarize=False)


def status(sha, result, description, url=None):
    if not re.fullmatch('[0-9a-f]{40}', sha):
        raise ValueError('invalid commit SHA')
    # Admission and acceptance may be hours apart. Metadata edits do not
    # change the queue SHA, so read the live title before reporting success.
    ref = os.environ.get('GITHUB_REF_NAME', '')
    if result == 'success' and ref.startswith('gh-readonly-queue/main/'):
        # The PR API can still report the base from before an unrelated merge.
        # Use the same fixed group base as the admission check.
        group = re.fullmatch(r'gh-readonly-queue/main/pr-([1-9][0-9]*)-([0-9a-f]{40})', ref)
        if not group:
            raise ValueError('invalid merge group ref')
        pull = api(f'pulls/{group[1]}')
        check_title(pull['title'], group[2])
        if os.getenv('INTEGRATION_URL'):
            from eternal_build.services import integration
            if (pull['draft'] or pull['state'] != 'open' or pull['base']['ref'] != 'main'
                    or api(f'git/ref/heads/{ref}')['object']['sha'] != sha
                    or api('git/ref/heads/main')['object']['sha'] != group[2]):
                raise ValueError('merge group is no longer current')
            from eternal_build.services import production
            tree = integration.git('rev-parse', sha + '^{tree}')
            if production.eligible(group[2], tree):
                admission = integration.admit(integration.read()['state'], group[1], pull['head']['sha'], group[2], tree)
                if admission['candidate']:
                    integration.check_artifact(admission['candidate'])
                    description = 'RPM closure and acceptance passed'
    api(f'statuses/{sha}', {'state': result, 'context': 'RPM transaction',
                          'description': description,
                          'target_url': url or f'{os.environ["GITHUB_SERVER_URL"]}/{os.environ["GITHUB_REPOSITORY"]}/actions/runs/{os.environ["GITHUB_RUN_ID"]}'})


def staging_dispatch(root, phase, wave):
    return coordinator_post('https://eternal-build-staging.robertsturla.workers.dev/next',
                            f'urn:eternal:wave:{root}:{phase}:{wave}',
                            json.dumps({'root': str(root), 'phase': phase, 'wave': wave}).encode())


def coordinator_post(url, audience, body):
    audience = urllib.parse.quote(audience, safe='')
    identity = urllib.request.Request(
        os.environ['ACTIONS_ID_TOKEN_REQUEST_URL'] + '&audience=' + audience,
        headers={'Authorization': 'Bearer ' + os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']})
    with urllib.request.urlopen(identity, timeout=10) as response:
        token = json.load(response)['value']
    request = urllib.request.Request(
        url, data=body,
        headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json', 'User-Agent': 'eternal-build'})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        reason = error.headers.get('X-Dispatch-Error', error.reason)
        raise ValueError(f'staging coordinator HTTP {error.code} ({reason})') from error


def dispatch(args):
    state, context = read(args.transaction)
    if not state['pending'] and not state['builds']:
        status(state['commit'], 'success', 'No RPM changes')
        return
    if state['pending'] and (os.environ.get('GITHUB_EVENT_NAME') == 'merge_group'
                             or context['source_ref'].removeprefix('refs/heads/').startswith('gh-readonly-queue/')):
        raise ValueError('merge queue cannot dispatch builds; rebuild the PR against main')
    # A moving branch must not dispatch workers from a newer source tree.
    remote = subprocess.check_output(['git', 'ls-remote', 'origin', context['source_ref']], text=True).split()
    if len(remote) != 2 or remote[0] != state['commit']:
        raise ValueError('source ref moved; start a transaction for the new commit')
    phase = 'build' if state['pending'] else 'accept'
    if context.get('staging'):
        response = staging_dispatch(context['root_run'], phase, state['wave'])
    else:
        response = api('actions/workflows/ci.yml/dispatches', {
            'ref': context['source_ref'],
            'inputs': {'phase': phase, 'snapshot_run': os.environ['GITHUB_RUN_ID'], 'wave': str(state['wave']),
                       'source_sha': state['commit'], 'pr_number': str(context.get('pr_number') or '')}})
    if not response or not response.get('workflow_run_id'):
        raise ValueError('GitHub did not return the dispatched workflow run')
    status(state['commit'], 'pending', f'RPM {"build" if state["pending"] else "acceptance"} wave {state["wave"]}',
           url=response['html_url'])
    summary(f"[Open {phase} wave {state['wave']}]({response['html_url']})")
    print(response['html_url'])
