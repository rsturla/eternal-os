#!/usr/bin/env python3
"""Plan dependency rebuilds and assemble fixed repository views for one main build."""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import urllib.error


ROOT = Path(__file__).resolve().parents[1]
# Callers also load this entry point by filename outside the scripts directory.
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from planner import evidence, repository
from planner.repository import (
    RPMX, baseline_interface, baseline_packages, baseline_rpm, binary_directory, capture,
    checked_binaries, digest, frozen_view, inspect_rpm, load_state, primary, provenance,
    read_remote, run, snapshot_key, verify_repairs, view, write,
)
from planner.fingerprints import archive_fingerprint, dependency_contract, fingerprint
from planner.impact import remember, verify_capabilities, verify_linkage
from planner.inputs import tree_inputs
from planner.report import report
from planner.readiness import bootstrap_wave, resolve_targets
from planner.graph import (
    ARCHES, architectures, build_dependencies, decide_wave, dependencies, eligible_packages, next_packages,
    planned_provides, previous_inputs, published_inputs, published_locks, ready_packages,
)
from planner.model import (
    BuildTarget, Package, Published, Target, Transaction,
)

_INPUTS_SPEC = importlib.util.spec_from_file_location('recipe_inputs', ROOT / 'scripts/recipe-inputs.py')
if _INPUTS_SPEC is None or _INPUTS_SPEC.loader is None:
    raise ImportError("cannot load inputs helper")
recipe_inputs = importlib.util.module_from_spec(_INPUTS_SPEC)
_INPUTS_SPEC.loader.exec_module(recipe_inputs)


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
            plan = json.loads(capture(RPMX, 'plan', recipe, '--arch', arch, '--json'))['plan']
            cells = plan['cells']
            outputs = [output for cell in cells for output in cell['outputs']]
            targets[arch] = {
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
    return result


def initialise(args: argparse.Namespace) -> None:
    import yaml
    if args.state.exists():
        raise ValueError(f'transaction already exists: {args.state}')
    arch = getattr(args, 'arch', 'all')
    arches = ARCHES if arch == 'all' else (arch,)
    recipes = catalog(arches)
    previous: Published = {'hashes': {}}
    if args.published:
        try:
            previous = read_remote(args.published.rstrip('/') + '/build-state.json', json.load)
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
        evidence.authenticate(args.published, previous)
        args.build_release = max(args.build_release, previous.get('build_release', 0) + 1)
        if previous.get('commit'):
            run('git', '-C', ROOT, 'merge-base', '--is-ancestor', previous['commit'], args.commit)
    selected = (sorted(name for name, data in recipes.items() if previous['hashes'].get(name) != data['hash'])
                if args.packages == 'changed' else json.loads(args.packages))
    if set(selected) - recipes.keys():
        raise ValueError('selected package has no recipe')
    baseline = {}
    for arch in arches:
        repository = args.state.parent / 'baseline' / arch
        run('mergerepo_c', '--repo', args.base_url.rstrip('/') + '/rolling/' + arch,
            '--outputdir', repository, '--no-database', '--nogroups', '--noupdateinfo', '--compress-type=gz')
        baseline[arch] = baseline_packages(repository)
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
    # A legacy release cannot tell us which indirect providers its RPMs
    # used. Rebuild only owners missing history, once, alongside real work.
    reasons = {name: ['recipe inputs changed'] for name in selected}
    reasons.update(repair_reasons)
    if args.published and selected:
        history = previous.get('consumed', {})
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
    state: Transaction = {'schema': 2, 'arches': list(arches), 'commit': args.commit, 'tree': capture('git', '-C', ROOT, 'rev-parse', 'HEAD^{tree}').strip(), 'catalog': recipes, 'baseline': baseline,
                       'published': previous, 'requirements': requirements, 'policy': policy, 'pending': selected, 'wave': 0,
                       'build_release': args.build_release, 'builds': {}, 'interfaces': {},
                       'baseline_interfaces': {}, 'requested': selected,
                       'repairs': sorted(repair_reasons), 'reasons': reasons}
    if args.published:
        evidence.restore(state, args.published)
    state['pending'] = select_wave(state, args, set(selected))
    write(args.state, state)
    emit(state)


def build_inputs(tree, package):
    return tree_inputs(ROOT, tree, package)


def reuse(args: argparse.Namespace) -> None:
    """Carry verified builds into a new source tree; accept everything again."""
    if args.state.exists():
        raise ValueError(f'transaction already exists: {args.state}')
    if capture('git', '-C', ROOT, 'rev-parse', 'HEAD').strip() != args.commit or capture(
            'git', '-C', ROOT, 'status', '--porcelain', '--untracked-files=normal').strip():
        raise ValueError('reuse requires a clean checkout of the new commit')
    state = load_state(args.previous)
    if state.get('schema') != 2:
        raise ValueError('incompatible transaction fingerprints; start a fresh transaction')
    if not state['builds'] or any(not 0 <= build['wave'] < state['wave'] for build in state['builds'].values()):
        raise ValueError('reuse needs a completed wave')
    if state['pending'] and (state.get('repositories') or not set(state['pending']) <= state.get('reasons', {}).keys()):
        raise ValueError('inconsistent pending wave checkpoint')
    old_tree = capture('git', '-C', ROOT, 'rev-parse', state['commit'] + '^{tree}').strip()
    if old_tree != state['tree']:
        raise ValueError('reused source tree differs from its commit')
    tree = capture('git', '-C', ROOT, 'rev-parse', args.commit + '^{tree}').strip()
    for path in ('rebuild-policy.yaml', 'rebuild-requirements.yaml'):
        if capture('git', '-C', ROOT, 'rev-parse', f'{old_tree}:{path}') != capture(
                'git', '-C', ROOT, 'rev-parse', f'{tree}:{path}'):
            raise ValueError('rebuild policy changed; start a fresh transaction')
    recipes = catalog(architectures(state))
    if set(state['catalog']) - recipes.keys():
        raise ValueError('recipes were removed; start a fresh transaction')
    changed = sorted(name for name in recipes
                     if build_inputs(old_tree, name) != build_inputs(tree, name))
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
    state['reused_from'] = {'commit': state['commit'], 'tree': old_tree,
                          'packages': sorted(set(state['builds']) - set(changed) - retry)}
    state['commit'] = args.commit
    state['tree'] = tree
    state['catalog'] = recipes
    state['invalidated'] = sorted(set(changed) | retry)
    if not state['pending'] or changed:
        state['wave_start'] = state['wave']
    elif state['wave'] - state.get('wave_start', 0) >= 32:
        raise ValueError('checkpoint exhausted the rebuild wave limit')
    if not state['pending']:
        state['repairs'] = []
    state['build_release'] = max(args.build_release, state['build_release'] + state['wave'] + 1)
    state.pop('repositories', None)
    state['requested'] = sorted(set(state['requested']) | set(changed))
    state['reasons'] = next_packages(state)
    shutil.copytree(args.previous.parent / 'baseline', args.state.parent / 'baseline')
    state['pending'] = select_wave(state, args, set(state['reasons']))
    write(args.state, state)
    emit(state)


def select_wave(state: Transaction, args, waiting: set[str]) -> list[str]:
    """Try the frozen snapshot first. Order repairs to avoid repeated work."""
    eligible = eligible_packages(state, waiting)
    state.pop('snapshot', None)
    if not waiting:
        state['blocked'] = {}
        return []
    artifacts = getattr(args, 'artifacts', Path('.work/candidates'))
    cache = getattr(args, 'cache', Path(os.environ.get('RPMX_CACHE', Path.home() / '.cache/rpmx/cas')))
    repository = frozen_view(state, args.state, artifacts, cache)
    snapshot = repository.resolve().as_uri()
    release = state['build_release'] + state['wave']
    directory = args.state.parent / 'readiness' / f'wave-{state["wave"]}'

    def probe(package: str, arch: str):
        evidence = directory / package / arch
        if evidence.exists():
            shutil.rmtree(evidence)
        print(f'Checking inputs for {package}/{arch}', file=sys.stderr, flush=True)
        return recipe_inputs.resolve(RPMX, ROOT / 'packages' / package / 'package.yaml',
                                     arch, snapshot, cache, evidence, release)

    results = resolve_targets(eligible, architectures(state), probe)
    state['snapshot'] = repository.name
    ready, state['blocked'] = decide_wave(state, eligible, results)
    if not ready:
        details = json.dumps(state['blocked'], sort_keys=True, indent=2)
        raise ValueError(f'no buildable package in the dependency closure; '
                         f'provide a compatible seed or explicit bootstrap stage:\n{details}')
    return ready


def advance(args: argparse.Namespace) -> None:
    state = load_state(args.state)
    if not state['pending']:
        emit(state)
        return
    wave = state['wave']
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
            state['builds'][package] = {'wave': wave, 'view': view, 'targets': targets}
    # All siblings consumed the same old view. Publish their fingerprints into
    # state together, so iteration order cannot affect follow-on selection.
    for package in state['pending']:
        state['interfaces'][package] = {arch: state['builds'][package]['targets'][arch]['fingerprint'] for arch in architectures(state)}
    state['invalidated'] = sorted(set(state.get('invalidated', [])) - set(state['pending']))
    state['reasons'] = next_packages(state)
    state['wave'] += 1
    state['pending'] = select_wave(state, args, set(state['reasons']))
    if state['pending'] and (args.final or state['wave'] - state.get('wave_start', 0) >= 32):
        raise ValueError(f'rebuild closure did not settle: {state["reasons"]}')
    write(args.state, state)
    emit(state)


def emit(state: Transaction) -> None:
    print(json.dumps({'packages': state['pending'], 'wave': state['wave'],
                      'complete': not state['pending'], 'built': sorted(state['builds'])}, separators=(',', ':')))


def seal(args: argparse.Namespace) -> None:
    state = load_state(args.state)
    if state['pending']:
        raise ValueError('cannot accept an unfinished rebuild closure')
    verify_capabilities(state)
    verify_linkage(state)
    verify_repairs(state, args.artifacts)
    view(args)
    state['repositories'] = {arch: digest(args.output / arch / 'repodata/repomd.xml') for arch in architectures(state)}
    write(args.state, state)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    operations = parser.add_subparsers(dest='operation', required=True)
    for name in ('plan', 'dry-run', 'explain'):
        command = operations.add_parser(name, help='inspect a saved decision without dispatching builds')
        command.add_argument('--state', type=Path, required=True)
        if name == 'explain':
            command.add_argument('package')
        command.set_defaults(function=report)
    for name, function in [('init', initialise), ('reuse', reuse), ('advance', advance), ('view', view), ('seal', seal)]:
        command = operations.add_parser(name)
        command.add_argument('--state', type=Path, required=True)
        if name in ('init', 'reuse', 'advance'):
            command.add_argument('--cache', type=Path, default=Path(os.environ.get('RPMX_CACHE', Path.home() / '.cache/rpmx/cas')))
        command.set_defaults(function=function)
        if name == 'init':
            command.add_argument('--arch', choices=['all', *ARCHES], default='all')
            command.add_argument('--packages', default='changed', help='changed or a JSON array')
            command.add_argument('--base-url', default='https://packages.eternal.sturla.tech')
            command.add_argument('--published', help='Read published recipe hashes from this URL')
            command.add_argument('--commit', default=capture('git', '-C', ROOT, 'rev-parse', 'HEAD').strip())
            command.add_argument('--build-release', type=int, required=True)
        elif name == 'reuse':
            command.add_argument('--previous', type=Path, required=True)
            command.add_argument('--artifacts', type=Path, required=True)
            command.add_argument('--commit', default=capture('git', '-C', ROOT, 'rev-parse', 'HEAD').strip())
            command.add_argument('--build-release', type=int, required=True)
        else:
            command.add_argument('--artifacts', type=Path, required=True)
            if name == 'advance':
                command.add_argument('--final', action='store_true')
            else:
                command.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.function(args)


if __name__ == '__main__':
    main()
