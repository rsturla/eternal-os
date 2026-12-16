"""Plan dependency rebuilds and assemble fixed repository views for one main build."""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import urllib.error


ROOT = Path(__file__).resolve().parents[3]

from eternal_build.evidence import generation as evidence, recovery, seed
from eternal_build.adapters.events import event, identity, operation
from eternal_build.adapters.storage import readiness_lock, save_state
from eternal_build.domain.state import InvalidTransition
from eternal_build.adapters import repository
from eternal_build.adapters.repository import (
    RPMX, baseline_interface, baseline_packages, baseline_rpm, binary_directory, capture,
    checked_binaries, digest, frozen_view, inspect_rpm, load_state, primary, provenance,
    read_remote, run, snapshot_key, verify_repairs, view, write,
)
from eternal_build.evidence.fingerprints import archive_fingerprint, dependency_contract, fingerprint
from eternal_build.planner.checkpoint import candidate_inputs, invalidate
from eternal_build.planner.convergence import record_wave
from eternal_build.planner.impact import remember, verify_capabilities, verify_linkage
from eternal_build.planner.inputs import CHECKPOINT_INPUTS, selected as changed_recipes, tests_only, tree_inputs
from eternal_build.planner.report import report
from eternal_build.planner.providers import choices
from eternal_build.planner.readiness import bootstrap_wave, resolve_targets
from eternal_build.planner.graph import (
    ARCHES, architectures, decide_wave, dependency_indexes, eligible_packages, next_packages,
    DependencyIndex, previous_inputs, published_inputs, published_locks, ready_packages,
)
from eternal_build.domain.requests import Advance, Export, Initialise, Resume
from eternal_build.domain.model import (
    Build, BuildTarget, Package, Published, Target, Transaction,
)

from eternal_build.adapters import rpmx as recipe_inputs


def capability(requirement):
    return requirement.split()[0]


def catalog(arches=ARCHES, *, root_packages=None) -> dict[str, Package]:
    import yaml
    hashes = dict(line.split() for line in capture(ROOT / 'scripts/package-hash.sh').splitlines())
    result: dict[str, Package] = {}
    for recipe in sorted((ROOT / 'packages').glob('*/package.yaml')):
        document = yaml.safe_load(recipe.read_text())
        profile = yaml.safe_load((recipe.parent / document['build']['root']['profile']).read_text())
        installed = profile.get('packages', {}).get('install', []) if root_packages is None else root_packages
        candidate_repository = next((repository for repository in profile['repositories']
                                     if repository['id'] == 'eternal'), None)
        targets: dict[str, Target] = {}
        for arch in arches:
            plan = json.loads(capture(recipe_inputs.executable(), 'plan', recipe, '--arch', arch, '--json'))['plan']
            cells = plan['cells']
            outputs = [output for cell in cells for output in cell['outputs']]
            targets[arch] = {
                'test_packages': sorted({capability(value) for cell in cells for test in cell.get('tests', [])
                                         if not test.get('optional') for value in test.get('packages', [])}),
                'has_tests': any(not test.get('optional') for cell in cells for test in cell.get('tests', [])),
                'sources': sorted({cell['package'] for cell in cells}),
                'provides': sorted({output['name'] for output in outputs} |
                                   {capability(value) for output in outputs for value in output['provides']}),
                'requires': sorted({capability(value) for cell in cells for value in cell['packages'] + cell['sysroot']} |
                                   {capability(value) for output in outputs for value in output['requires']} |
                                   {capability(value) for cell in cells for step in cell['pipeline']
                                    for value in step['needs_packages'] + step['needs_sysroot']}),
                'build_requires': sorted({capability(value) for cell in cells for value in cell['packages'] + cell['sysroot']} |
                                         {capability(value) for cell in cells for step in cell['pipeline']
                                          for value in step['needs_packages'] + step['needs_sysroot']} |
                                         {capability(value) for value in installed} |
                                         {capability(value) for cell in cells for test in cell.get('build_tests', [])
                                          if not test.get('optional', False) for value in test.get('packages', [])}),
                'candidate_repository': ({'exclude': candidate_repository.get('exclude', [])}
                                         if candidate_repository is not None else None),
                'outputs': [{'name': output['name'], 'provides': sorted({output['name']} |
                             {capability(value) for value in output['provides']})} for output in outputs],
            }
        result[recipe.parent.name] = {'hash': hashes[recipe.parent.name], 'targets': targets}
        if pins := seed.pins(recipe):
            result[recipe.parent.name]['rhel_seed'] = pins
    return result


def initialise(args: Initialise) -> None:
    import yaml
    if args.state.exists():
        raise ValueError(f'transaction already exists: {args.state}')
    arch = getattr(args, 'arch', 'all')
    arches = ARCHES if arch == 'all' else (arch,)
    recipes = catalog(arches)
    previous: Published = {'hashes': {}}
    build_release = args.build_release
    queue_base = getattr(args, 'queue_base', None)
    baseline_url = args.base_url.rstrip('/') + '/rolling'
    indexes = {}
    if os.getenv('INTEGRATION_URL') and os.getenv('GITHUB_REF_NAME', '').startswith('ci/rebuild/'):
        from eternal_build.services.integration import baseline as integrated_baseline
        previous, baseline_url, indexes = integrated_baseline(
            args.published, args.published_base, args.state.parent / 'integrated')
        build_release = max(args.build_release, previous.get('build_release', 0) + 1)
    elif queue_base:
        from eternal_build.services.refresh import queue_baseline
        if not args.published:
            raise ValueError('queue requires a rolling repository')
        run('git', '-C', ROOT, 'merge-base', '--is-ancestor', queue_base, args.commit)
        previous = queue_baseline(ROOT, args.published, queue_base)
        build_release = max(args.build_release, previous.get('build_release', 0) + 1)
    elif args.published:
        try:
            previous = read_remote(args.published.rstrip('/') + '/build-state.json', json.load)
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
        evidence.authenticate(args.published, previous)
        build_release = max(args.build_release, previous.get('build_release', 0) + 1)
        if previous.get('commit'):
            run('git', '-C', ROOT, 'merge-base', '--is-ancestor', previous['commit'],
                getattr(args, 'published_base', None) or args.commit)
    # The audited manifest used hashes that included shared infrastructure.
    # Only translate hashes for recipes unchanged since the published commit.
    hashes = previous['hashes']
    if recovery.audited(previous):
        changed = set(changed_recipes(sorted(recipes), previous['commit']))
        hashes = {name: recipes[name]['hash'] if name in recipes and name not in changed else value
                  for name, value in hashes.items()}
    selected = (sorted(name for name, data in recipes.items() if hashes.get(name) != data['hash'])
                if args.packages == 'changed' else json.loads(args.packages))
    if (not isinstance(selected, list) or not all(isinstance(name, str) for name in selected)
            or len(set(selected)) != len(selected)):
        raise ValueError('packages must be a JSON array of unique recipe names')
    if set(selected) - recipes.keys():
        raise ValueError('selected package has no recipe')
    baseline = {}
    for arch in arches:
        repository = args.state.parent / 'baseline' / arch
        source = baseline_url + '/' + arch
        if indexes:
            from eternal_build.adapters import repodata
            pinned = args.state.parent / 'pinned' / arch
            repodata.snapshot(source, pinned, None)
            if digest(pinned / 'repodata/repomd.xml') != indexes[arch]:
                raise ValueError('rolling index changed since confirmation')
        run('mergerepo_c', '--repo', source,
            '--outputdir', repository, '--no-database', '--nogroups', '--noupdateinfo', '--compress-type=gz')
        baseline[arch] = baseline_packages(repository)
        if indexes:
            expected = baseline_packages(pinned)
            for entry in expected:
                entry['url'] = source + '/' + entry['url']
            if sorted(expected, key=str) != sorted(baseline[arch], key=str):
                raise ValueError('rolling packages differ from the pinned index')
    for name in selected:
        if recipes[name].get('rhel_seed'):
            seed.require_absent(name, baseline)
    requirements = provenance.load()
    repair_reasons: dict[str, list[str]] = {}
    if requirements:
        with tempfile.TemporaryDirectory(prefix='eternal-provenance-') as temporary:
            for arch in arches:
                for entry in baseline[arch]:
                    receipt = provenance.read(baseline_rpm(entry, Path(temporary)))
                    reasons = provenance.failures(receipt, requirements, arch)
                    if reasons:
                        owners = [name for name, recipe in recipes.items() if entry['source'] in recipe['targets'][arch]['sources']]
                        if not owners:
                            raise ValueError(f'external baseline package needs repaired build inputs: {entry["name"]}: {reasons}')
                        for owner in owners:
                            repair_reasons.setdefault(owner, []).extend(reasons)
        selected = sorted(set(selected) | repair_reasons.keys())
    # A missing provider list can hide indirect inputs. Repair any gaps left
    # after receipt recovery, including a gap on just one architecture.
    reasons = {name: ['recipe inputs changed'] for name in selected}
    reasons.update(repair_reasons)
    recovered: Published | None = None
    if args.published and selected:
        history = previous.get('consumed', {})
        locks = recovery.recover(previous, recipes, baseline, args.state.parent / 'baseline')
        if locks:
            history = {name: {arch: sorted(lock) for arch, lock in targets.items()}
                       for name, targets in locks.items()}
            recovered = {'hashes': hashes, 'locked': locks, 'consumed': history}
            print(f'Recovered {sum(map(len, locks.values()))} published target locks', file=sys.stderr)
        for arch in arches:
            sources = {entry['source'] for entry in baseline[arch]}
            for name, recipe in recipes.items():
                if arch not in history.get(name, {}) and sources.intersection(recipe['targets'][arch]['sources']):
                    reasons.setdefault(name, ['missing published input history'])
        selected = sorted(reasons)
    policy = yaml.safe_load((ROOT / 'rebuild-policy.yaml').read_text()) or {}
    for provider, consumers in policy.items():
        if provider not in recipes or not isinstance(consumers, list) or set(consumers) - recipes.keys() - {'*'}:
            raise ValueError(f'invalid rebuild policy: {provider}')
    state: Transaction = {'schema': 3, 'arches': list(arches), 'commit': args.commit, 'tree': capture('git', '-C', ROOT, 'rev-parse', 'HEAD^{tree}').strip(), 'catalog': recipes, 'baseline': baseline,
                       'published': previous, 'requirements': requirements, 'policy': policy, 'pending': selected, 'wave': 0,
                       'build_release': build_release, 'builds': {}, 'interfaces': {},
                       'baseline_interfaces': {}, 'requested': selected,
                       'repairs': sorted(repair_reasons), 'reasons': reasons}
    if recovered is not None:
        state['recovered'] = recovered
    if args.published:
        evidence.restore(state, args.published)
    if (checkpoint := getattr(args, 'checkpoint', None)) is not None:
        from eternal_build.services.refresh import refresh
        if refresh(ROOT, state, args, checkpoint):
            state['reasons'] = next_packages(state)
        elif queue_base:
            raise ValueError('queue checkpoint is stale; rebuild the PR against main before requeueing')
    elif queue_base and selected:
        raise ValueError('no complete checkpoint for this PR head; run PR CI before requeueing')
    if queue_base and state['reasons']:
        raise ValueError('queue requires new builds; rebuild the PR against main: '
                         + ', '.join(sorted(state['reasons'])))
    state['pending'] = select_wave(state, args, set(state['reasons']))
    # Provider selection can discover work even with no outstanding repairs.
    if queue_base and state['pending']:
        raise ValueError('queue requires provider changes; rebuild the PR against main: '
                         + ', '.join(state['pending']))
    save_state(args.state, state)
    emit(state)


def build_inputs(tree, package):
    return tree_inputs(ROOT, tree, package)


def reuse(args: Resume) -> None:
    """Carry verified builds into a new source tree and recheck acceptance separately."""
    if args.state.exists():
        raise ValueError(f'transaction already exists: {args.state}')
    if capture('git', '-C', ROOT, 'rev-parse', 'HEAD').strip() != args.commit or capture(
            'git', '-C', ROOT, 'status', '--porcelain', '--untracked-files=normal').strip():
        raise ValueError('reuse requires a clean checkout of the new commit')
    state = load_state(args.previous)
    if not state['builds'] or any(not 0 <= build['wave'] < state['wave'] for build in state['builds'].values()):
        raise ValueError('reuse needs a completed wave')
    if state['pending'] and (state.get('repositories') or not set(state['pending']) <= state.get('reasons', {}).keys()):
        raise ValueError('inconsistent pending wave checkpoint')
    old_tree = capture('git', '-C', ROOT, 'rev-parse', state['commit'] + '^{tree}').strip()
    if old_tree != state['tree']:
        raise ValueError('reused source tree differs from its commit')
    tree = capture('git', '-C', ROOT, 'rev-parse', args.commit + '^{tree}').strip()
    if capture('git', '-C', ROOT, 'diff', '--name-only', old_tree, tree, '--', *CHECKPOINT_INPUTS):
        raise ValueError('checkpoint inputs changed; start a fresh transaction')
    recipes = catalog(architectures(state))
    if set(state['catalog']) - recipes.keys():
        raise ValueError('recipes were removed; start a fresh transaction')
    changed = sorted(name for name in recipes
                     if recipes[name] != state['catalog'].get(name)
                     or build_inputs(old_tree, name) != build_inputs(tree, name))
    for name in set(changed) & state['builds'].keys():
        if (state['catalog'][name]['hash'] != recipes[name]['hash']
                and build_inputs(old_tree, name) != build_inputs(tree, name)
                and tests_only(ROOT, old_tree, tree, name)):
            state['builds'][name].setdefault('built_recipe', state['catalog'][name]['hash'])
            changed.remove(name)
    for arch in architectures(state):
        baseline = args.previous.parent / 'baseline' / arch
        inventory = baseline_packages(baseline)
        if state.get('published', {}).get('evidence'):
            # The stored dependency lists came from signed RPM headers.
            # Verify the remaining fields, including the RPM checksums.
            for entry, saved in zip(inventory, state['baseline'][arch]):
                entry.update(provides=saved['provides'], requires=saved['requires'])
        if inventory != state['baseline'][arch]:
            raise ValueError('reused baseline metadata differs from the transaction')
        for package, build in state['builds'].items():
            directory = binary_directory(args.artifacts, package, arch, build['wave'])
            record = checked_binaries(directory, package, arch)
            expected = {rpm['file']: rpm['sha256'] for rpm in build['targets'][arch]['rpms']}
            target = build['targets'][arch]
            if (record.get('view') != build['view'] or record.get('consumed') != target['consumed']
                    or record.get('locked') != target.get('locked')):
                raise ValueError(f'reused input evidence differs from transaction: {package}/{arch}')
            if record['binaries'] != expected:
                raise ValueError(f'reused candidate differs from transaction: {package}/{arch}')
    retry = set(state.get('invalidated', [])) | set(state['pending'])
    # Queue revalidation needs the original lock for every retained target.
    # Older resumes sometimes carried the RPMs without those locks.
    locks = {}
    for name in sorted(set(state['builds']) - set(changed) - retry):
        paths = [readiness_lock(state['builds'][name]['wave'], name, arch) for arch in architectures(state)]
        if all((args.previous.parent / path).is_file() for path in paths):
            locks[name] = paths
        else:
            retry.add(name)
    invalidate(state, set(changed) | retry)
    state['reused_from'] = {'commit': state['commit'], 'tree': old_tree,
                          'packages': sorted(state['builds'])}
    state['commit'] = args.commit
    state['tree'] = tree
    state['catalog'] = recipes
    if not state['pending'] or changed:
        state['wave_start'] = state['wave']
        state.pop('closure_history', None)
    elif state['wave'] - state.get('wave_start', 0) >= 32:
        raise ValueError('checkpoint exhausted the rebuild wave limit')
    if not state['pending']:
        state['repairs'] = []
    state['build_release'] = max(args.build_release, state['build_release'] + state['wave'] + 1)
    state.pop('repositories', None)
    state['requested'] = sorted(set(state['requested']) | set(changed))
    indexes = dependency_indexes(state)
    state['reasons'] = next_packages(state, indexes)
    # Only roll back a directory we created. A retry must never merge an old
    # baseline with the one just verified against the previous checkpoint.
    baseline = args.state.parent / 'baseline'
    readiness = args.state.parent / 'readiness'
    baseline.mkdir(parents=True)
    created_readiness = False
    try:
        readiness.mkdir()
        created_readiness = True
        for name in state['builds']:
            for path in locks[name]:
                destination = args.state.parent / path
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(args.previous.parent / path, destination)
        shutil.copytree(args.previous.parent / 'baseline', baseline, dirs_exist_ok=True)
        state['pending'] = select_wave(state, args, set(state['reasons']), indexes)
        save_state(args.state, state)
    except BaseException:
        if not args.state.exists():
            shutil.rmtree(baseline)
            if created_readiness:
                shutil.rmtree(readiness)
        raise
    emit(state)


def select_wave(state: Transaction, args, waiting: set[str], indexes: list[DependencyIndex] | None = None) -> list[str]:
    """Try the frozen snapshot first. Order repairs to avoid repeated work."""
    state.pop('snapshot', None)
    indexes = dependency_indexes(state, indexes)
    checks = {}
    if state.get('interfaces'):
        for index in indexes:
            for name in state['catalog']:
                if name not in waiting and (options := choices(index, name)):
                    checks[name, index.arch] = options
    candidates = {name for name, _ in checks}
    if not waiting and not candidates:
        state['blocked'] = {}
        return []
    artifacts = getattr(args, 'artifacts', Path('.work/candidates'))
    cache = getattr(args, 'cache', Path(os.environ.get('RPMX_CACHE', Path.home() / '.cache/rpmx/cas')))
    tool = getattr(args, 'rpmx', None) or recipe_inputs.executable()
    repository = frozen_view(state, args.state, artifacts, cache, tool=tool)
    snapshot = repository.resolve().as_uri()
    release = state['build_release'] + state['wave']
    directory = args.state.parent / 'readiness' / f'wave-{state["wave"]}'

    def probe(package: str, arch: str):
        evidence = directory / package / arch
        if evidence.exists():
            shutil.rmtree(evidence)
        print(f'Checking inputs for {package}/{arch}', file=sys.stderr, flush=True)
        return recipe_inputs.resolve(tool, ROOT / 'packages' / package / 'package.yaml',
                                     arch, snapshot, cache, evidence, release)

    # A provider change can create a repair wave even after ordinary ABI
    # invalidation has settled. Reuse each probe as the worker readiness lock.
    arches = architectures(state)
    results = {}
    if candidates:
        with operation('resolve.providers', **identity(state), packages=len(candidates), arches=arches):
            results = resolve_targets(sorted(candidates), arches, probe)
        transitions: dict[str, list[str]] = {}
        for (name, arch), options in checks.items():
            if results[name, arch] is not None:
                transitions.setdefault(name, []).append(f'cannot resolve competing providers on {arch}')
                continue
            selected = recipe_inputs.resolved_binaries(directory / name / arch, arch)
            for choice in options:
                if reason := choice.reason(selected, arch):
                    transitions.setdefault(name, []).append(reason)
        waiting = waiting.union(transitions)
    eligible = eligible_packages(state, waiting, indexes) if waiting else []
    admitted = set(eligible)
    for name in candidates - admitted:
        # The next wave will use a different repository. Only dispatched
        # packages need locks in the checkpoint sent to source workers.
        shutil.rmtree(directory / name)
    if not waiting:
        state['blocked'] = {}
        return []
    results = {key: result for key, result in results.items() if key[0] in admitted}
    remaining = sorted(set(eligible) - candidates)
    if remaining:
        with operation('resolve', **identity(state), packages=len(remaining), arches=arches):
            results.update(resolve_targets(remaining, arches, probe))
    if candidates:
        state['reasons'].update(transitions)
    state['snapshot'] = repository.name
    ready, state['blocked'] = decide_wave(state, eligible, results, indexes)
    if not ready:
        details = json.dumps(state['blocked'], sort_keys=True, indent=2)
        raise ValueError(f'no buildable package in the dependency closure; '
                         f'provide a compatible seed or explicit bootstrap stage:\n{details}')
    return ready


def advance(args: Advance) -> None:
    state = load_state(args.state)
    if not state['pending']:
        emit(state)
        return
    wave = state['wave']
    completed: dict[str, Build] = {}
    with tempfile.TemporaryDirectory(prefix='eternal-abi-') as temporary:
        for package in state['pending']:
            targets: dict[str, BuildTarget] = {}
            view = None
            for arch in architectures(state):
                directory = binary_directory(args.artifacts, package, arch, wave)
                record = checked_binaries(directory, package, arch)
                if record['view'] != state['interfaces']:
                    raise ValueError(f'{package} was built against another transaction view')
                view = record['view']
                rpms = [inspect_rpm(directory / name) for name in record['binaries']]
                if any(rpm['arch'] not in (arch, 'noarch') for rpm in rpms):
                    raise ValueError(f'foreign architecture in {directory}')
                state['baseline_interfaces'].setdefault(package, {})
                if arch not in state['baseline_interfaces'][package]:
                    state['baseline_interfaces'][package][arch] = baseline_interface(state, package, arch, Path(temporary))
                targets[arch] = {'rpms': rpms, 'requires': sorted({value for rpm in rpms for value in rpm['requires']}),
                                 'provides': sorted({value for rpm in rpms for value in rpm['provides']}),
                                 'consumed': record['consumed'],
                                 'fingerprint': remember(state, package, rpms)}
                if 'locked' in record:
                    targets[arch]['locked'] = record['locked']
            if view is None:
                raise ValueError(f"{package} has no architecture build view")
            completed[package] = {'wave': wave, 'view': view, 'targets': targets,
                                  'candidate_inputs': candidate_inputs(state, targets)}
    # All siblings consumed the same old view. Publish their fingerprints into
    # state together, so iteration order cannot affect follow-on selection.
    state['builds'].update(completed)
    for package in state['pending']:
        state['interfaces'][package] = {arch: state['builds'][package]['targets'][arch]['fingerprint'] for arch in architectures(state)}
    state['invalidated'] = sorted(set(state.get('invalidated', [])) - set(state['pending']))
    indexes = dependency_indexes(state)
    state['reasons'] = next_packages(state, indexes)
    state['wave'] += 1
    state['pending'] = select_wave(state, args, set(state['reasons']), indexes)
    record_wave(state, indexes, args.state, args.final)
    save_state(args.state, state)
    emit(state)


def emit(state: Transaction) -> None:
    event('decision', **identity(state), pending=len(state['pending']), blocked=len(state.get('blocked', {})),
          built=len(state['builds']), reused=len(state.get('reused_from', {}).get('packages', [])))
    print(json.dumps({'packages': state['pending'], 'wave': state['wave'],
                      'complete': not state['pending'], 'built': sorted(state['builds'])}, separators=(',', ':')))


def seal(args: Export) -> None:
    state = load_state(args.state)
    if state['pending']:
        raise InvalidTransition('cannot accept an unfinished rebuild closure')
    verify_capabilities(state)
    verify_linkage(state)
    verify_repairs(state, args.artifacts)
    with operation('seal.repository', **identity(state)):
        view(args)
    state['repositories'] = {arch: digest(args.output / arch / 'repodata/repomd.xml') for arch in architectures(state)}
    save_state(args.state, state)
