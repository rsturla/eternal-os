"""Build and check the native RHEL ladder from a private seed snapshot."""

import hashlib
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
    seed, = snapshot.glob('golang-bin-*.rpm')
    version = subprocess.check_output(['rpm', '-qp', '--qf', '%{VERSION}', seed], text=True)
    outputs: dict[str, dict[str, str]] = {}
    chain = []
    for stage in plan['stages']:
        tools = {'golang-bin': version}
        for parent in stage['inputs']:
            tools.update(outputs[parent])
        outputs[stage['name']] = {}
        for path in stage['recipes']:
            recipe = yaml.safe_load(Path(path).read_text())
            target = recipe['package']
            if not re.fullmatch(r'golang-1\.\d+', target['name']):
                continue
            tool, = [p for p in recipe['build']['packages'] if p.startswith('golang-')]
            minimum = go_minimum(path, cache)
            compiler = tools.get(tool)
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
    plan = json.loads(subprocess.check_output([
        RPMX, 'bootstrap', 'plan', BASE / 'bootstrap.yaml', '--arch', arch, '--json']))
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
        if stage['fixed_point'] or stage['extra_sysroot']:
            raise ValueError('unsupported stage policy')
        profile = yaml.safe_load((BASE / stage['profile']).read_text())
        profile['packages']['install'].extend(stage['extra_tools'])
        repository, = profile['repositories']
        repository['baseurl'] = seed.as_uri()
        repository['exclude'] = sorted({p for group in stage['replaces'].values() for p in group})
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
