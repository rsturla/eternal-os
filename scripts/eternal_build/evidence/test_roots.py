"""Read rpmx acceptance locks from the downloaded job, independent of runner paths."""

import hashlib
from pathlib import Path
import re


CHECKSUM = re.compile(r'sha512:[0-9a-f]{128}')
IMAGE = re.compile(r'sha256:[0-9a-f]{64}')


def _lock(directory: Path, environment: dict) -> Path:
    # The report may name an absolute path on a different runner. Only use
    # the run and environment IDs to resolve the local copy.
    parts = Path(environment['lock']).parts[-5:]
    if (len(parts) != 5 or parts[0] != 'evidence' or parts[2:] != (
            'environments', environment['id'], 'root.lock.yaml')
            or not all(re.fullmatch('[a-zA-Z0-9_-]+', value) for value in (parts[1], parts[3]))):
        raise ValueError('invalid acceptance environment path')
    path = directory.joinpath('run', *parts)
    if not path.resolve().is_relative_to(directory.resolve()):
        raise ValueError('acceptance lock is outside the evidence directory')
    return path


def collect(directory: Path, report: dict, arch: str) -> list[dict]:
    import yaml

    roots = []
    seen = set()
    for environment in report['environments']:
        if environment['status'] != 'passed' or environment['id'] in seen:
            raise ValueError('failed or duplicate acceptance environment')
        seen.add(environment['id'])
        raw = _lock(directory, environment).read_bytes()
        lock = yaml.safe_load(raw)
        if (lock['document'] != 'rpmx-root-lock' or lock['version'] != 2
                or lock['profile'] != 'package-acceptance' or lock['archs'] != [arch]
                or lock['root_digest'] != environment['root_digest']):
            raise ValueError('acceptance environment differs from its lock')
        builders = {}
        for role in ('resolver', 'installer'):
            image = lock['builder'][role]
            if image['architecture'] != arch:
                raise ValueError('wrong acceptance builder architecture')
            builders[role] = image['digest']
        packages = [{'arch': target, 'name': item['name'], 'evr': item['evr'],
                     'checksum': item['checksum'], 'origin': item['origin']['kind']}
                    for target, entries in lock['packages'].items() for item in entries]
        roots.append({'lock': hashlib.sha256(raw).hexdigest(), 'root': lock['root_digest'],
                      'assembly': environment['assembly_identity'], 'builders': builders,
                      'packages': packages})
    return roots


def verify(roots: list[dict], arch: str, subjects: list[Path]) -> None:
    """Require a tested subject from this build in each installed environment."""
    digests = set()
    for rpm in subjects:
        with rpm.open('rb') as stream:
            digests.add('sha512:' + hashlib.file_digest(stream, 'sha512').hexdigest())
    if not roots:
        raise ValueError('missing acceptance environments')
    for root in roots:
        if (not re.fullmatch('[0-9a-f]{64}', root['lock'])
                or not CHECKSUM.fullmatch(root['root']) or not CHECKSUM.fullmatch(root['assembly'])
                or any(not IMAGE.fullmatch(root['builders'][role]) for role in ('resolver', 'installer'))):
            raise ValueError('invalid acceptance environment identity')
        installed = set()
        for item in root['packages']:
            if (item['arch'] not in (arch, 'noarch') or not item['name'] or not item['evr']
                    or item['origin'] not in ('candidate', 'repository')
                    or not CHECKSUM.fullmatch(item['checksum'])):
                raise ValueError('invalid acceptance provider')
            if item['origin'] == 'candidate':
                installed.add(item['checksum'])
        if not installed.intersection(digests):
            raise ValueError('no accepted binary installed in test root')
