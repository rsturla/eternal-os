#!/usr/bin/env python3
"""Resolve recipe inputs against the same profile used by source preparation."""

import copy
import json
from pathlib import Path
import subprocess

import yaml


def snapshot_profile(recipe, repository, destination):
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


def resolve_profile(rpmx, recipe, arch, profile, cache, output, build_release=None):
    command = [rpmx, 'inputs', recipe, '--arch', arch, '--profile', profile,
               '--cache', cache, '--output', output, '--json']
    if build_release is not None:
        command.extend(['--build-release', build_release])
    result = subprocess.run(list(map(str, command)), capture_output=True, text=True)
    (output / 'stdout.log').write_text(result.stdout)
    (output / 'stderr.log').write_text(result.stderr)
    # Use the durable application report, not terminal text or exit status alone.
    report = json.loads((output / 'run-report.json').read_text())
    if result.returncode == 0 and report['outcome'] == 'passed':
        return None
    diagnostic = report.get('primary') or {}
    if (diagnostic.get('code') == 'RPMX-ROOT-007'
            and 'Failed to resolve the transaction' in diagnostic.get('message', '')):
        return diagnostic
    raise RuntimeError(f'input resolution failed for {recipe.parent.name}/{arch}: '
                       f'{diagnostic}\n{result.stderr}')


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
