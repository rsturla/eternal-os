"""Build and check the native RHEL ladder from a private seed snapshot."""

import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tarfile

import yaml


BASE = Path(__file__).resolve().parents[3] / 'bootstrap'
RPMX = os.environ.get('RPMX', 'rpmx')


def bootstrap_plan(arch):
    return json.loads(subprocess.check_output([
        RPMX, 'bootstrap', 'plan', BASE / 'bootstrap.yaml', '--arch', arch, '--json']))


def stage_profile(stage):
    if stage['fixed_point'] or stage['extra_sysroot']:
        raise ValueError('unsupported stage policy')
    profile = yaml.safe_load((BASE / stage['profile']).read_text())
    profile['packages']['install'].extend(stage['extra_tools'])
    return profile


def stage_exclusions(stage):
    if stage['seed']:
        return set()
    return {name for group in stage['replaces'].values() for name in group}


def step_inputs(steps, *, testing=False):
    for step in steps:
        if step['needs_packages'] or step['needs_sysroot']:
            yield from step['needs_packages']
            # Tests can only verify an already declared target sysroot.
            if not testing:
                yield from step['needs_sysroot']
        else:
            yield from step['needs']


def recipe_inputs(plan):
    if plan['source_assembly']:
        yield from step_inputs(plan['source_assembly']['steps'])
    for cell in plan['cells']:
        yield from cell['packages']
        yield from cell['sysroot']
        yield from step_inputs(cell['pipeline'])
        for test in cell['build_tests']:
            if not test['optional'] and test['skip'] is None:
                yield from test['packages']
                yield from step_inputs(test['pipeline'], testing=True)


def provided(requirement, offers):
    name, *constraint = requirement.split()
    matching = [offer.split() for offer in offers if offer.split()[0] == name]
    if not constraint or not matching:
        return bool(matching)
    # Never hide a seed requirement on the strength of a name match alone.
    rpm = import_module('rpm')
    flags = {'<': rpm.RPMSENSE_LESS, '>': rpm.RPMSENSE_GREATER, '=': rpm.RPMSENSE_EQUAL}
    flags['<='] = flags['<'] | flags['=']
    flags['>='] = flags['>'] | flags['=']
    op, evr = constraint
    needed = rpm.ds((name, flags[op], evr), rpm.RPMTAG_REQUIRENAME)
    return any(needed.Compare(rpm.ds((name, flags[offer[1]], offer[2]), rpm.RPMTAG_PROVIDENAME))
               for offer in matching if len(offer) == 3)


def seed_packages(plan) -> list[str]:
    """Collect external build requirements before the seed repository exists."""
    seed: dict[str, None] = {}
    outputs: dict[str, set[str]] = {}
    for stage in plan['stages']:
        available = set().union(*(outputs[parent] for parent in stage['inputs']))
        excluded = stage_exclusions(stage)
        required = stage_profile(stage)['packages']['install']
        produced: set[str] = set()
        for path in stage['recipes']:
            recipe = json.loads(subprocess.check_output([
                RPMX, 'plan', path, '--arch', stage['arch'], '--profile', BASE / stage['profile'], '--json']))
            required.extend(recipe_inputs(recipe['plan']))
            epoch = yaml.safe_load(Path(path).read_text())['package'].get('epoch', 0)
            for cell in recipe['plan']['cells']:
                # cell.package names the source. Only binary outputs are installable.
                evr = f"{epoch}:{cell['version']}-{cell['release']}"
                for output in cell['outputs']:
                    produced.add(f"{output['name']} = {evr}")
                    produced.update(output['provides'])
        # Only direct parent repositories are visible. A stage cannot supply itself.
        for requirement in required:
            name = requirement.split()[0]
            if provided(requirement, available):
                continue
            if name in excluded or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._+-]*', name):
                raise ValueError(f"{stage['name']}: unavailable seed requirement {requirement!r}")
            seed[name] = None
        outputs[stage['name']] = produced
    if not seed:
        raise ValueError('empty bootstrap seed')
    return list(seed)


def digest(path):
    with path.open('rb') as stream:
        return 'sha512:' + hashlib.file_digest(stream, 'sha512').hexdigest()


def go_minimum(recipe, cache):
    fetch = json.loads(subprocess.check_output([RPMX, 'fetch', recipe, '--cache', cache, '--json']))
    archive, = [s for s in fetch['sources'] if s['name'].endswith('.src.tar.gz')]
    with tarfile.open(archive['path']) as source:
        stream = source.extractfile('go/src/cmd/dist/buildtool.go')
        if stream is None:
            raise ValueError('missing Go bootstrap version source')
        text = stream.read().decode()
    match = re.search(r'^const minBootstrap = "go([0-9.]+)"$', text, re.MULTILINE)
    if not match:
        raise ValueError(f'{recipe}: cannot determine the upstream Go bootstrap minimum')
    return match[1]


def go_version(value):
    if not re.fullmatch(r'1\.\d+(?:\.\d+)?', value):
        raise ValueError(f'unsupported Go version: {value}')
    major, minor, *patch = map(int, value.split('.'))
    return major, minor, patch[0] if patch else 0


def check_go_chain(plan, snapshot, cache):
    """Check the compiler visible to each Go recipe before building any stage."""
    # A self-host stage declares the external compiler replaced by its parent.
    replacements = {(parent, name): names for stage in plan['stages'] for parent in stage['inputs']
                    for name, names in stage['replaces'].items()}
    outputs: dict[str, dict[str, str]] = {}
    chain = []
    for stage in plan['stages']:
        tools = {name: version for parent in stage['inputs'] for name, version in outputs[parent].items()}
        outputs[stage['name']] = {}
        for path in stage['recipes']:
            recipe = yaml.safe_load(Path(path).read_text())
            target = recipe['package']
            # Recognize the upstream toolchain even if the distribution renames its RPM.
            if (target.get('cpe', {}).get('product') != 'go'
                    and not any(source['name'] == f"go{target['version']}.src.tar.gz"
                                for source in recipe.get('sources', []))):
                continue
            packages = set(recipe['build']['packages'])
            external = replacements.get((stage['name'], target['name']), [])
            candidates = packages.intersection(tools.keys() | set(external))
            if len(candidates) != 1:
                raise ValueError(f'{path}: cannot identify bootstrap compiler')
            tool, = candidates
            if tool in tools:
                compiler = tools[tool]
            else:
                seeds = [rpm for rpm in snapshot.glob('*.rpm') if rpm.name.rsplit('-', 2)[0] == tool]
                if len(seeds) != 1:
                    raise ValueError(f'{path}: expected one seed compiler RPM for {tool}')
                seed, = seeds
                compiler = subprocess.check_output(['rpm', '-qp', '--qf', '%{VERSION}', seed], text=True)
            minimum = go_minimum(path, cache)
            if not compiler or go_version(compiler) < go_version(minimum):
                raise ValueError(f'{path} requires Go >= {minimum}, found {tool} {compiler}. '
                                 'Add a compatible intermediate compiler stage or update the seed.')
            outputs[stage['name']][target['name']] = target['version']
            chain.append({'stage': stage['name'], 'target': target['version'], 'minimum': minimum,
                          'compiler': tool, 'version': compiler})
    return chain


def inventory(directory):
    result = {path.name: digest(path) for path in sorted(directory.glob('*.rpm'))}
    if not result:
        raise ValueError(f'no RPMs in {directory}')
    return result


def seed_inventory(directory):
    if any(p.is_symlink() or not p.is_file() for p in directory.iterdir()):
        raise ValueError('seed must contain only regular files')
    packages = inventory(directory)
    expected = ''.join(f'{value[7:]}  ./{name}\n' for name, value in packages.items())
    if expected != (directory / 'SHA512SUMS').read_text():
        raise ValueError('seed inventory differs from the captured snapshot')
    return packages


def check_inputs(records, allowed):
    if not records:
        raise ValueError('empty RPM input list')
    for item in records:
        if item['checksum'] not in allowed:
            raise ValueError(f'unknown input {item["name"]} {item["checksum"]}')
    return {item['checksum'] for item in records}


def verify(output, arch, allowed, *, check_receipt=None):
    report = json.loads((output / 'run-report.json').read_text())
    if report['outcome'] != 'passed':
        raise ValueError(f'build failed in {output}')
    directory = output / arch
    locks = [directory / 'source/source-root.lock.json']
    locks.extend(Path(item['lock']) for item in report['environments'])
    consumed = set()
    for lock in locks:
        packages = yaml.safe_load(lock.read_text())['packages']
        consumed.update(check_inputs([p for group in packages.values() for p in group], allowed))
    binaries = inventory(directory)
    if set(binaries) != {Path(p).name for p in report['artifacts']['rpms']}:
        raise ValueError(f'RPM inventory differs from build report in {directory}')
    for name in binaries:
        receipt = json.loads(subprocess.check_output([RPMX, 'provenance', directory / name]))
        if receipt['schema'] != 1 or receipt['roots_complete'] is not True:
            raise ValueError(f'incomplete build roots for {name}')
        consumed.update(check_inputs(receipt['inputs'], allowed))
        if check_receipt:
            check_receipt(directory / name, receipt)
    return binaries, consumed


def index(directory):
    subprocess.run(['createrepo_c', '--quiet', '--checksum', 'sha512', directory], check=True)


def main():
    arch = platform.machine()
    plan = bootstrap_plan(arch)
    snapshot = BASE / '.work/rhel' / arch
    inputs = seed_inventory(snapshot)
    # rpmx saves resolved roots beside the CAS. Never import a prior run's roots.
    cache = BASE / '.work/rhel-cache' / arch / 'cas'
    cache.parent.mkdir(parents=True)
    plan['go_compilers'] = check_go_chain(plan, snapshot, cache)
    for item in plan['go_compilers']:
        print(f"Go {item['target']} requires >= {item['minimum']}, "
              f"using {item['compiler']} {item['version']}", flush=True)
    run = BASE / '.work/rhel-build' / arch
    run.mkdir(parents=True)
    seed = BASE / '.work/rhel-repo' / arch
    seed.mkdir(parents=True)
    for filename in inputs:
        os.link(snapshot / filename, seed / filename)
    index(seed)
    (run / 'plan.json').write_text(json.dumps(plan, indent=2))
    binary = shutil.which(RPMX)
    if not binary:
        raise FileNotFoundError(RPMX)
    evidence = {
        'seed': inputs, 'first_use': {}, 'stages': {}, 'arch': arch,
        'rpmx_revision': (BASE.parent / '.rpmx-revision').read_text().strip(),
        'rpmx_binary': digest(Path(binary)),
        'commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(),
    }
    completed: dict[str, tuple[Path, set[str]]] = {}
    unused = set(inputs.values())
    for stage in plan['stages']:
        profile = stage_profile(stage)
        repository, = profile['repositories']
        repository['baseurl'] = seed.as_uri()
        repository['exclude'] = sorted(stage_exclusions(stage))
        # DNF downloads use NAME-VERSION-RELEASE.ARCH.rpm. A replacement
        # must come from a declared parent even if DNF ignores an exclusion.
        allowed = {value for filename, value in inputs.items()
                   if filename.rsplit('-', 2)[0] not in repository['exclude']}
        for parent in stage['inputs']:
            directory, checksums = completed[parent]
            profile['repositories'].append({'id': parent, 'baseurl': directory.as_uri()})
            allowed.update(checksums)
        name = stage['name']
        path = run / f'{name}.profile.yaml'
        path.write_text(yaml.safe_dump(profile, sort_keys=False))
        repo = BASE / stage['repo']
        repo.mkdir(parents=True)
        recipes = {yaml.safe_load(Path(p).read_text())['package']['name']: p for p in stage['recipes']}
        consumed = set()
        for package in stage['order']:
            output = run / name / package
            subprocess.run([RPMX, 'build', recipes[package], '--profile', path,
                            '--arch', arch, '--cache', cache, '--output', output, '--source-date-epoch',
                            str(stage['source_date_epoch'])], check=True)
            binaries, checksums = verify(output, arch, allowed)
            consumed.update(checksums)
            for binary in binaries:
                os.link(output / arch / binary, repo / binary)
        index(repo)
        packages = inventory(repo)
        completed[name] = repo, set(packages.values())
        evidence['stages'][name] = packages
        new_inputs = unused & consumed
        introduced = sorted(f for f, value in inputs.items() if value in new_inputs)
        evidence['first_use'][name] = introduced
        unused.difference_update(consumed)
        print(f'{name}: {len(introduced)} new RHEL inputs, {len(inputs) - len(unused)} total', flush=True)
        (run / 'inventory.json').write_text(json.dumps(evidence, indent=2) + '\n')
