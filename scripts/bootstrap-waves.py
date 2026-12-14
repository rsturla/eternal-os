"""Discover downstream recipes after the explicit bootstrap stages."""

import argparse
import copy
import importlib.util
import json
import os
from pathlib import Path
import platform
import subprocess

import yaml

import rebootstrap as ladder


ROOT = ladder.BASE.parent
SPEC = importlib.util.spec_from_file_location('transaction', ROOT / 'scripts/build-transaction.py')
transaction = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(transaction)


def candidates(targets, waiting, available):
    """Return possible builds and definite blockers. rpmx checks versions and conflicts."""
    missing = {name: sorted(set(targets[name]['build_requires']) - available)
               for name in sorted(waiting)}
    return ([name for name, needs in missing.items() if not needs],
            {name: needs for name, needs in missing.items() if needs})


def provides(paths):
    result = subprocess.run(['rpm', '-qp', '--qf', '[%{PROVIDENAME}\\n]', *paths],
                            capture_output=True, text=True, check=True)
    return set(result.stdout.splitlines())


def initial_outputs(run, arch):
    plan = json.loads((run / 'plan.json').read_text())
    inventory = json.loads((run / 'inventory.json').read_text())
    snapshot = ladder.BASE / '.work/rhel' / arch
    if inventory['seed'] != ladder.seed_inventory(snapshot):
        raise ValueError('RHEL snapshot changed after the ladder')
    built = {}
    production = set()
    excluded = set()
    for stage in plan['stages']:
        repo = ladder.BASE / stage['repo']
        if ladder.inventory(repo) != inventory['stages'][stage['name']]:
            raise ValueError(f'changed stage repository: {repo}')
        excluded.update(p for group in stage['replaces'].values() for p in group)
        recipes = {Path(path).resolve() for path in stage['recipes']}
        for name in stage['order']:
            directory = run / stage['name'] / name / arch
            files = ladder.inventory(directory)
            if not files.items() <= inventory['stages'][stage['name']].items():
                raise ValueError(f'changed output: {directory}')
            # A later compiler build supersedes its own seed version.
            built[name] = [repo / filename for filename in files]
            # An available bootstrap variant still needs its production build.
            if (ROOT / 'packages' / name / 'package.yaml').resolve() in recipes:
                production.add(name)
            else:
                production.discard(name)
    seed = [snapshot / f for f in inventory['seed'] if f.rsplit('-', 2)[0] not in excluded]
    return built, seed, production


def freeze(directory, built, seed):
    directory.mkdir(parents=True)
    local = [path for outputs in built.values() for path in outputs]
    replacements = {p.name.rsplit('-', 2)[0] for p in local}
    for path in local + [p for p in seed if p.name.rsplit('-', 2)[0] not in replacements]:
        os.link(path, directory / path.name)
    ladder.index(directory)
    return set(ladder.inventory(directory).values())


def wave(arch, directory, profile, targets, waiting, built, seed, cache, plan_only):
    repository = directory / 'repository'
    allowed = freeze(repository, built, seed)
    profiles = {}
    possible, blocked = candidates(targets, waiting, provides(sorted(repository.glob('*.rpm'))))
    decision = {'arch': arch, 'candidates': possible, 'missing': blocked, 'ready': [], 'unresolved': {}}
    transaction.write(directory / 'wave.json', decision)
    for name in possible:
        recipe = ROOT / 'packages' / name / 'package.yaml'
        evidence = directory / 'inputs' / name
        evidence.mkdir(parents=True)
        selected = copy.deepcopy(profile)
        selected['repositories'] = [{'id': 'bootstrap-local' if seed else 'eternal',
                                     'baseurl': repository.as_uri()}]
        # rpmx applies patches in the source root before the first pipeline step.
        if yaml.safe_load(recipe.read_text()).get('patches') and 'patch' not in selected['packages']['install']:
            selected['packages']['install'].append('patch')
        profiles[name] = evidence / 'profile.yaml'
        profiles[name].write_text(yaml.safe_dump(selected, sort_keys=False))
        failure = transaction.recipe_inputs.resolve_profile(
            ladder.RPMX, recipe, arch, profiles[name], cache, evidence)
        if failure:
            decision['unresolved'][name] = failure
        else:
            decision['ready'].append(name)
        transaction.write(directory / 'wave.json', decision)
    ready = decision['ready']
    print(f'{directory.name}: {len(ready)} ready, {len(waiting) - len(ready)} blocked', flush=True)
    if plan_only or not ready:
        return set(ready)
    completed = {}
    for name in ready:
        output = directory / 'builds' / name
        subprocess.run([ladder.RPMX, 'build', ROOT / 'packages' / name / 'package.yaml',
                        '--profile', profiles[name], '--arch', arch, '--cache', cache,
                        '--output', output], check=True)
        binaries, _ = ladder.verify(output, arch, allowed)
        completed[name] = [output / arch / filename for filename in binaries]
    built.update(completed)
    return set(completed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan-only', action='store_true', help='resolve the first wave without building it')
    args = parser.parse_args()
    arch = platform.machine()
    run = ladder.BASE / '.work/rhel-build' / arch
    built, seed, production = initial_outputs(run, arch)
    work = ladder.BASE / '.work' / ('downstream-plan' if args.plan_only else 'downstream') / arch
    work.mkdir(parents=True)
    catalog = transaction.catalog([arch], root_packages=[])
    for phase, path in [('initial', ladder.BASE / 'profiles/rhel.profile.yaml'),
                        ('native', ROOT / 'profiles/native.profile.yaml')]:
        profile = yaml.safe_load(path.read_text())
        targets = {name: dict(record['targets'][arch]) for name, record in catalog.items()}
        for target in targets.values():
            target['build_requires'] = target['build_requires'] + profile['packages']['install']
        waiting = set(targets)
        if phase == 'initial':
            waiting.difference_update(production)
        else:
            seed = []
        number = 0
        while waiting:
            directory = work / f'{phase}-{number}'
            ready = wave(arch, directory, profile, targets, waiting, built, seed,
                         work / 'cache/cas', args.plan_only)
            if not ready:
                raise SystemExit(f'No progress. See {directory / "wave.json"}')
            if args.plan_only:
                return
            waiting -= ready
            number += 1


if __name__ == '__main__':
    main()
