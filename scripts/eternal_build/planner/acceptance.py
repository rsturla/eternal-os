"""Acceptance depends on installed test roots, independently of build locks."""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def policy():
    files = ('scripts/accept-rpms.py', 'scripts/eternal_build/planner/acceptance.py',
             '.github/workflows/_accept-rpm.yml', '.github/actions/setup-rpmx/action.yml',
             'profiles/eternal.profile.yaml', '.rpmx-revision')
    return hashlib.sha256(b''.join(hashlib.sha256((ROOT / name).read_bytes()).digest()
                                   for name in files if (ROOT / name).is_file())).hexdigest()


def installed(directory: Path, arch: str):
    """Read rpmx's actual native environments. Report.inputs lists the entire pool."""
    import yaml

    report = json.loads((directory / 'results.json').read_bytes())
    names: set[str] = set()
    roots = []
    for environment in report.get('environments', []):
        path = Path(environment['lock'])
        if not path.is_absolute():
            path = ROOT / path
        if not path.resolve().is_relative_to(directory.resolve()):
            raise ValueError('acceptance lock outside evidence directory')
        lock = yaml.safe_load(path.read_bytes())
        if (environment['status'] != 'passed' or lock['document'] != 'rpmx-root-lock'
                or lock['version'] != 2 or lock['archs'] != [arch]
                or not lock.get('root_digest') or lock['root_digest'] != environment['root_digest']):
            raise ValueError('acceptance lock differs from the tested environment')
        roots.append(lock['root_digest'])
        for packages in lock['packages'].values():
            names.update(rpm['name'] for rpm in packages)
    locks = {path.resolve() for path in directory.rglob('root.lock.yaml')}
    reported = {(ROOT / env['lock']).resolve() for env in report.get('environments', [])}
    if locks != reported:
        raise ValueError('incomplete acceptance environment report')
    return sorted(names), sorted(roots)


def inventory(state, arch):
    """Match the source-family replacement performed by repository.view."""
    built = [rpm for build in state['builds'].values() for rpm in build['targets'][arch]['rpms']]
    replaced = {rpm['source'] for rpm in built}
    return [rpm for rpm in state['baseline'][arch] if rpm.get('source') not in replaced] + built


def simple(name):
    # RPM header and primary metadata usually supply bare capability names.
    return not name.startswith('(') and not any(c in name for c in ' <>=\t')


def fingerprint(rpms, installed):
    # Include competing providers. A new provider can change resolution even
    # when the previously installed binary is still available.
    required = set(installed)
    for rpm in rpms:
        if rpm.get('name') in installed:
            required.update(rpm.get('requires', []))
            required.update(rpm.get('provides', []))
            required.update(rpm.get('exclusions', []))
    complete = installed and installed <= {rpm.get('name') for rpm in rpms}
    complete = complete and all(map(simple, required))
    files = {name for name in required if name.startswith('/')}
    inputs = sorted((rpm.get('name', ''), rpm.get('checksum') or rpm['sha256'])
                    for rpm in rpms if not complete or rpm.get('name') in required
                    or not required.isdisjoint(rpm.get('provides', []))
                    or not required.isdisjoint(rpm.get('exclusions', []))
                    or not all(map(simple, rpm.get('exclusions', [])))
                    or (files and any(item[0] in files for item in rpm.get('payload', []))))
    return hashlib.sha256(json.dumps(inputs).encode()).hexdigest()


def candidates(state, arch, packages):
    """Transfer possible providers, leaving version choice and installation to rpmx."""
    from collections import defaultdict

    if (not isinstance(packages, list) or not packages
            or not all(isinstance(name, str) and name in state['builds'] and name in state['catalog']
                       for name in packages)):
        raise ValueError('expected a nonempty list of built recipes for acceptance')

    providers = defaultdict(list)
    owners = {}
    for name, build in state['builds'].items():
        for rpm in build['targets'][arch]['rpms']:
            owners[rpm['name']] = name
    for rpm in inventory(state, arch):
        for path, *_ in rpm.get('payload', []):
            providers[path].append(rpm)
        for capability in {rpm['name'], *rpm['provides'], *rpm.get('exclusions', [])}:
            if not simple(capability):
                return sorted(state['builds'])
            providers[capability].append(rpm)
    pending = [name for name, owner in owners.items() if owner in packages]
    for package in packages:
        pending.extend(state['catalog'][package]['targets'][arch]['test_packages'])
    selected = set(packages)
    while pending:
        need = pending.pop()
        # rpmx handles rich dependencies against the complete view.
        if not simple(need):
            return sorted(state['builds'])
        for rpm in providers.pop(need, []):
            if rpm['name'] in owners:
                selected.add(owners[rpm['name']])
            pending.extend(rpm['requires'])
    return sorted(selected)
