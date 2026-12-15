"""Bind both native installation reports to a single staging candidate."""

from hashlib import sha256
from pathlib import Path
import re

from eternal_build.adapters.storage import read_json
from eternal_build.evidence.generation import canonical
from eternal_build.planner.graph import ARCHES

DIGEST = re.compile('[0-9a-f]{64}')


def check_inventory(transaction: dict, installed: list[str], arch: str) -> None:
    selected = []
    requested = []
    for rpm in transaction['rpms']:
        name = rpm['nevra']
        if (rpm['action'] != 'Install' or rpm['repo_id'] != '@stored_transaction(eternal)'
                or not name.endswith(('.' + arch, '.noarch'))):
            raise ValueError(f'unexpected package transaction for {name}')
        selected.append(name)
        if rpm['reason'] == 'User':
            requested.append(name)
        elif rpm['reason'] != 'Dependency':
            raise ValueError(f'unexpected package reason for {name}')
    if len(requested) != 1 or not requested[0].startswith('eternal-base-rolling-'):
        raise ValueError('expected only eternal-base as the image request')
    if (len(set(selected)) != len(selected) or sorted(selected) != sorted(installed)):
        raise ValueError(f'installed inventory differs from the solver transaction: {set(selected) ^ set(installed)}')


def staging_id(commit: str, run: str, baseline: str) -> str:
    if (not re.fullmatch('[0-9a-f]{40}', commit) or not re.fullmatch('[1-9][0-9]*', run)
            or not DIGEST.fullmatch(baseline)):
        raise ValueError('invalid staging candidate')
    return sha256(canonical({'schema': 'staging-base/v1', 'commit': commit,
                             'run': run, 'baseline': baseline})).hexdigest()


def combine(directory: Path, commit: str, run: str) -> dict:
    targets = {}
    baseline = None
    for arch in ARCHES:
        root = directory / f'base-{arch}'
        report = read_json(root / 'base.json')
        if baseline is None:
            baseline = report['baseline']
        if not isinstance(baseline, str):
            raise ValueError('missing baseline')
        if (report['schema'] != 'base-install/v1' or report['arch'] != arch
                or report['baseline'] != baseline or report['candidate'] != staging_id(commit, run, baseline)
                or report['requested'] != ['eternal-base']
                or report['log'] != sha256((root / 'install.log').read_bytes()).hexdigest()
                or not all(DIGEST.fullmatch(report[key]) for key in ('index', 'key', 'runner'))):
            raise ValueError(f'invalid or mixed base evidence for {arch}')
        check_inventory(report['transaction'], report['installed'], arch)
        targets[arch] = {'index': report['index'], 'key': report['key'],
                         'receipt': sha256(canonical(report)).hexdigest()}
    return {'schema': 'staging-base-matrix/v1', 'commit': commit, 'run': run,
            'baseline': baseline, 'targets': targets}
