"""Resolve recipe inputs against the same profile used by source preparation."""

import copy
import json
import os
import signal
from pathlib import Path
import re
import subprocess



def executable() -> str:
    return os.environ.get('RPMX', 'rpmx')


def snapshot_profile(recipe, repository, destination):
    import yaml
    document = yaml.safe_load(recipe.read_text())
    path = (recipe.parent / document['build']['root']['profile']).resolve()
    profile = yaml.safe_load(path.read_text())
    for entry in profile['repositories']:
        if entry.get('id') == 'eternal':
            entry['baseurl'] = repository.rstrip('/') + '/$basearch'
    destination.write_text(yaml.safe_dump(profile, sort_keys=False))
    return destination


def resolve(rpmx, recipe, arch, repository, cache, output, build_release):
    """Return an unsatisfied-input diagnostic; all other failures are fatal."""
    output.mkdir(parents=True)
    profile = snapshot_profile(recipe, repository, output / 'profile.yaml')
    return resolve_profile(rpmx, recipe, arch, profile, cache, output, build_release)


def run_solver(command, output, timeout=1200):
    """Stream diagnostics to disk and terminate the full resolver group on timeout."""
    output.mkdir(parents=True, exist_ok=True)
    with (output / 'stdout.log').open('wb') as stdout, (output / 'stderr.log').open('wb') as stderr:
        with subprocess.Popen(command, stdout=stdout, stderr=stderr, start_new_session=True) as process:
            try:
                return process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise


def resolve_profile(rpmx, recipe, arch, profile, cache, output, build_release=None):
    command = [rpmx, 'inputs', recipe, '--arch', arch, '--profile', profile,
               '--cache', cache, '--output', output, '--json']
    if build_release is not None:
        command.extend(['--build-release', build_release])
    report_path = output / 'run-report.json'
    report_path.unlink(missing_ok=True)
    target = f'{recipe.parent.name}/{arch}'
    try:
        code = run_solver(list(map(str, command)), output)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f'input resolution timed out for {target}, see {output}') from error

    def failure(message):
        stderr = (output / 'stderr.log').read_text(errors='replace')
        return RuntimeError(f'{message} for {target} (exit {code}): {stderr}')

    try:
        report = json.loads(report_path.read_text())
    except (OSError, ValueError) as error:
        raise failure('no valid rpmx report') from error
    if not isinstance(report, dict) or report.get('outcome') not in ('passed', 'failed'):
        raise failure('no valid rpmx report')
    if code == 0 and report['outcome'] == 'passed':
        return None
    diagnostic = report.get('primary')
    if not isinstance(diagnostic, dict) or not isinstance(diagnostic.get('message'), str):
        raise failure('no valid rpmx report')
    if (code > 0 and report['outcome'] == 'failed' and diagnostic.get('code') == 'RPMX-ROOT-007'
            and 'Failed to resolve the transaction' in diagnostic['message']):
        return diagnostic
    raise failure(f'input resolution failed with {diagnostic}')


def verify_resolution(planned, prepared, arch):
    """Compare locked packages by role, retaining test roots independently.

    Root closure digests include machine-local repository URLs. Only the URL
    of the frozen Eternal view may differ between coordinator and worker.
    """
    def normalized(record):
        record = copy.deepcopy(record)
        if (record.get('document') != 'rpmx-build-inputs' or record.get('version') != 1
                or record.get('target') != arch or not record.get('recipe')):
            raise ValueError(f'invalid input record for {arch}')
        inputs = record['inputs']
        roots = [inputs['root'], inputs.get('sysroot'), *(inputs.get('tests') or {}).values()]
        for root in filter(None, roots):
            root.pop('closure_digest', None)
            for repo in root['repositories']:
                if repo['id'] == 'eternal':
                    repo.pop('baseurl', None)
        return record

    if normalized(planned) != normalized(prepared):
        raise ValueError(f'prepared inputs differ from readiness locks for {arch}')


def verify_build_receipt(rpm, receipt, inputs):
    """Compare the embedded build inputs with the source worker's locked roots."""
    expected: set[tuple[str, str]] = set()
    for role, root in [('build', inputs['root']), ('sysroot', inputs.get('sysroot'))]:
        if root:
            expected.update((role, package['checksum']) for packages in root['packages'].values()
                            for package in packages)
    if not receipt or not receipt.get('roots_complete') or not expected:
        raise ValueError(f'{rpm}: missing complete build-root provenance')
    actual = {(item['root'], item['checksum']) for item in receipt['inputs']}
    if actual != expected:
        raise ValueError(f'{rpm}: consumed RPMs differ from locked build inputs')


def resolved_binaries(output: Path, arch: str) -> set[str]:
    """Project a fresh readiness lock onto the same roots as published input history."""
    try:
        record = json.loads((output / 'inputs' / f'{arch}.json').read_text())
        # rpmx hashes the assembled bundle. The source worker checks the
        # exact digest against the independently prepared bundle.
        if (record['document'] != 'rpmx-build-inputs' or type(record['version']) is not int
                or record['version'] != 1 or record['target'] != arch
                or not re.fullmatch(r'sha512:[0-9a-f]{128}', record['recipe'])):
            raise ValueError('unexpected input header')
        inputs = record['inputs']
        roots = [inputs['root'], inputs.get('sysroot'), *(inputs.get('tests') or {}).values()]
        selected: set[str] = set()
        for root in roots:
            if root is None:
                continue
            for packages in root['packages'].values():
                if not isinstance(packages, list):
                    raise ValueError('invalid root packages')
                for package in packages:
                    name = package['name']
                    if not isinstance(name, str) or not name:
                        raise ValueError('missing binary name')
                    if package['origin'].get('repository') == 'eternal':
                        selected.add(name)
        return selected
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ValueError(f'invalid input record for {arch} in {output}') from error
