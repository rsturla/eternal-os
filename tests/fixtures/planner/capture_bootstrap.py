"""Reduce local x86_64 bootstrap evidence without copying seed material."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess

import yaml


def digest(path):
    with path.open('rb') as source:
        return 'sha512:' + hashlib.file_digest(source, 'sha512').hexdigest()


def capture(work, experiment):
    arch = 'x86_64'
    run = work / 'rhel-build' / arch
    initial = work / 'downstream-plan' / arch / 'initial-0'
    first, second = (work / 'smoke' / f'test-{i}' for i in (0, 1))
    sources = {}

    def record(path, root=work):
        sources[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()

    def read(path, root=work):
        record(path, root)
        return json.loads(path.read_text())

    inventory = read(run / 'inventory.json')
    revision = subprocess.check_output(
        ['git', 'show', inventory['commit'] + ':.rpmx-revision'], text=True,
        cwd=Path(__file__).resolve().parents[3]).strip()
    assert inventory['rpmx_revision'] == revision
    manifest = work.parent / 'bootstrap.yaml'
    record(manifest, work.parent)
    policy = yaml.safe_load(manifest.read_text())
    assert policy['name'] == 'eternal-rhel'
    assert [stage['name'] for stage in policy['stages']] == list(inventory['stages'])
    stages = []
    for name, outputs in inventory['stages'].items():
        consumed = {}
        repositories = set()
        for path in sorted((run / name).glob(f'*/{arch}/source/source-root.lock.json')):
            record(path)
            for package in yaml.safe_load(path.read_text())['packages'][arch]:
                repo = package['origin']['repository']
                repositories.add(repo)
                if repo == 'rhel':
                    assert package['checksum'] in inventory['seed'].values()
                    continue
                assert package['checksum'] in inventory['stages'][repo].values()
                key = package['name']
                item = dict(repository=repo, evr=package['evr'], checksum=package['checksum'])
                assert consumed.setdefault(key, item) == item
        assert repositories
        stages.append(dict(name=name, inputs=sorted(repositories), consumed=consumed,
                           additional_seed_rpms=len(inventory['first_use'][name]), outputs=outputs))

    record(experiment / 'verified.log', experiment)
    rejected, = re.findall(r'unknown input make (sha512:[a-f0-9]{128})', (experiment / 'verified.log').read_text())
    plan = read(initial / 'wave.json')
    catalog = read(experiment / 'catalog.json', experiment)
    assert plan['arch'] == arch and not plan['unresolved']
    for name in plan['ready']:
        report = initial / 'inputs' / name / 'run-report.json'
        assert json.loads(report.read_text())['outcome'] == 'passed'
    for name, gaps in plan['missing'].items():
        assert set(gaps) <= set(catalog[name]['build_requires'])
    # Already satisfied requirements cannot affect this initial resolution replay.
    outputs = {name: [o['name'] for o in catalog[name]['outputs']]
               for name in sorted(set(plan['ready']) | set(plan['missing']))}
    before, after = read(first / 'wave.json'), read(second / 'wave.json')
    assert before['ready'] == ['scdoc'] and not after['ready']
    assert not before['unresolved'] and not after['unresolved']
    directory = first / 'builds' / 'scdoc' / arch
    binaries = {}
    for binary in sorted(directory.glob('*.rpm')):
        name = binary.name.rsplit('-', 2)[0]
        assert name in outputs['scdoc'] and name not in binaries
        assert not (first / 'repository' / binary.name).exists()
        built = digest(binary)
        published = digest(second / 'repository' / binary.name)
        assert built == published
        binaries[name] = dict(built=built, published=published)
    assert set(binaries) == set(outputs['scdoc'])
    lock = directory / 'source/source-root.lock.json'
    record(lock)
    locked = yaml.safe_load(lock.read_text())['packages'][arch]
    inputs = {p['name']: p['checksum'] for p in locked if p['checksum'] not in inventory['seed'].values()}
    return dict(arch=arch, seed='rhel', commit=inventory['commit'], rpmx=inventory['rpmx_revision'],
                source_sha256=sources, stages=stages, rejected_make=rejected,
                ready=plan['ready'], missing=plan['missing'], outputs=outputs,
                smoke=dict(inputs=inputs, binaries=binaries,
                           before=before['missing']['rpm'], after=after['missing']['rpm']))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('work', type=Path)
    parser.add_argument('experiment', type=Path)
    parser.add_argument('--check', action='store_true', help='compare with the fixture without rewriting it')
    args = parser.parse_args()
    data = capture(args.work, args.experiment)
    fixture = Path(__file__).with_name('bootstrap.yaml')
    if args.check:
        if data != yaml.safe_load(fixture.read_text()):
            raise SystemExit('bootstrap evidence differs from the recorded fixture')
    else:
        fixture.write_text(yaml.safe_dump(data, default_flow_style=None, sort_keys=False, width=120))
