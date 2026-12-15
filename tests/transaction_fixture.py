"""Small valid transaction for tests exercising persisted worker state."""


def checkpoint(*, pending=(), completed=None, arches=('x86_64',), wave=0, commit='commit'):
    completed = completed or {}
    names = sorted(set(completed).union(pending))
    catalog = {}
    for name in names:
        catalog[name] = {'hash': 'recipe', 'targets': {
            arch: dict(sources=[name], build_requires=[], requires=[], provides=[name],
                       outputs=[dict(name=name, provides=[name])], candidate_repository=None)
            for arch in arches}}
    builds = {name: dict(wave=number, view={}, targets={
        arch: dict(fingerprint='one', consumed=[], requires=[], provides=[name],
                   rpms=[dict(name=name, file=name + '.rpm', sha256='a' * 64)])
        for arch in arches}) for name, number in completed.items()}
    return dict(schema=2, commit=commit, tree='tree', wave=wave, build_release=1, arches=list(arches),
                catalog=catalog, reasons={p: ['requested'] for p in pending}, pending=list(pending),
                builds=builds, policy={}, published={}, requested=names, repairs=[], requirements=[],
                baseline={arch: [] for arch in arches}, baseline_interfaces={},
                interfaces={name: dict.fromkeys(arches, 'one') for name in completed})


ACCEPTANCE_PLAN = {'cells': [{'id': '', 'tests': [{'name': 'smoke'}]}]}


def acceptance_report(arch):
    return {'document': 'rpmx-run-report', 'version': 1, 'operation': 'accept',
            'outcome': 'passed', 'acceptance': 'completed',
            'tests': [{'name': 'smoke', 'cell_id': '', 'output': None, 'status': 'passed',
                       'target_arch': arch, 'execution_arch': arch}]}


def write_acceptance(directory, arch, rpm):
    import hashlib
    import json

    lock = directory / 'run/evidence/attempt/environments/native/root.lock.yaml'
    lock.parent.mkdir(parents=True)
    root = 'sha512:' + 'a' * 128
    builder = {'architecture': arch, 'digest': 'sha256:' + 'b' * 64}
    package = {'name': 'probe', 'evr': '1-1', 'origin': {'kind': 'candidate'},
               'checksum': 'sha512:' + hashlib.sha512(rpm.read_bytes()).hexdigest()}
    lock.write_text(json.dumps({'document': 'rpmx-root-lock', 'version': 2, 'profile': 'package-acceptance',
                                'archs': [arch], 'builder': {'installer': builder, 'resolver': builder},
                                'packages': {arch: [package]}, 'root_digest': root}))
    report = acceptance_report(arch)
    report['environments'] = [{'id': 'native', 'lock': str(lock), 'root_digest': root,
                               'assembly_identity': 'sha512:' + 'c' * 128, 'status': 'passed'}]
    (directory / 'plan.json').write_text(json.dumps({'plan': ACCEPTANCE_PLAN}))
    (directory / 'results.json').write_text(json.dumps(report))
