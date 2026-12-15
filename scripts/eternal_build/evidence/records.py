"""Audit original input locks and RPM receipts alongside an accepted candidate."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re

from eternal_build.adapters.storage import read_json
from eternal_build.evidence import acceptance, provenance
from eternal_build.services import artifacts


def fingerprint(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return sha256(encoded.encode('ascii')).hexdigest()


def _schema(record: dict, key: str, version: int) -> bool:
    return type(record.get(key)) is int and record[key] == version


def partition(lock: dict, arch: str) -> tuple[dict, dict]:
    """Retain package checksums per role. Aggregate payloads include test RPMs."""
    if (lock.keys() != {'document', 'version', 'target', 'inputs', 'recipe', 'payloads'}
            or lock['document'] != 'rpmx-build-inputs' or not _schema(lock, 'version', 1)
            or lock['target'] != arch or not re.fullmatch('sha512:[0-9a-f]{128}', lock['recipe'])):
        raise ValueError('invalid target input lock')
    inputs = deepcopy(lock['inputs'])
    if inputs.keys() != {'root', 'sysroot', 'tests', 'cross'} or not inputs['root']:
        raise ValueError('missing or unknown input roles')
    tests = inputs.pop('tests')
    roots = [inputs['root'], *tests.values()]
    if inputs['sysroot'] is not None:
        roots.append(inputs['sysroot'])
    checksums = set()
    for root in roots:
        if (root.get('document') != 'rpmx-root-lock' or not _schema(root, 'version', 2)
                or not root.get('packages') or not root.get('closure_digest')):
            raise ValueError('incomplete root lock')
        for role in ('installer', 'resolver'):
            if not re.fullmatch('sha256:[0-9a-f]{64}', root['builder'][role]['digest']):
                raise ValueError('unresolved builder')
        # The original lock digest is retained in the exact build record.
        del root['closure_digest']
        for repo in root['repositories']:
            if repo['id'] == 'eternal':
                repo.pop('baseurl', None)
        for packages in root['packages'].values():
            for package in packages:
                if not re.fullmatch('sha512:[0-9a-f]{128}', package['checksum']):
                    raise ValueError('invalid provider checksum')
                checksums.add(package['checksum'])
    if not checksums or sorted(checksums) != sorted(lock['payloads']):
        raise ValueError('locked providers differ from payload inventory')
    return inputs, tests


def verify_receipt(receipt: dict, rpm: dict, sources: dict, inputs: dict) -> None:
    if (not _schema(receipt, 'schema', 1) or receipt.get('roots_complete') is not True
            or receipt.get('source') not in sources or receipt.get('output') != rpm['name']
            or receipt.get('arch') != rpm['arch']):
        raise ValueError('RPM receipt differs from candidate')
    expected = sorted((role, arch, item['name'], item['evr'], item['srpm'], item['checksum'])
                      for role, root in [('build', inputs['root']), ('sysroot', inputs['sysroot'])]
                      if root for arch, packages in root['packages'].items() for item in packages)
    actual = sorted((item['root'], item['arch'], item['name'], item['evr'], item['source'], item['checksum'])
                    for item in receipt['inputs'])
    if not expected or expected != actual:
        raise ValueError('RPM receipt differs from locked providers')


def audit(candidate: Path, pool: Path, tree: str, commit: str) -> dict:
    """Compare the legacy accepted tree with source-worker evidence. No reuse grant."""
    from eternal_build.services.publication import verify_candidate
    state = verify_candidate(candidate, tree, commit)
    policy = fingerprint({'policy': state['policy'], 'requirements': state['requirements']})
    records = {}
    for name, build in state['builds'].items():
        package = candidate / 'packages' / name
        bundle = pool / f"source-w{build['wave']}-{name}"
        manifest = read_json(package / 'manifest.json')
        artifacts.verify_file(bundle / 'manifest.json', artifacts.digest(package / 'manifest.json'))
        sources = {s['file']: s['sha256'] for s in manifest['sources']}
        release = manifest.get('build_release')
        if (not isinstance(release, str) or not re.fullmatch('[1-9][0-9]*', release)
                or len(sources) != len(manifest['sources'])
                or any(not file.endswith(f'+build{release}.src.rpm') for file in sources)):
            raise ValueError('invalid source release')
        targets = {}
        for arch in state['arches']:
            lock_path = bundle / 'inputs' / f'{arch}.json'
            lock_digest = manifest['targets'][arch]['inputs']
            artifacts.verify_file(lock_path, lock_digest)
            lock = read_json(lock_path)
            inputs, tests = partition(lock, arch)
            rpms = build['targets'][arch]['rpms']
            outputs = {}
            for rpm in rpms:
                if not rpm['evr'][2].endswith('+build' + release):
                    raise ValueError('binary release differs from source release')
                receipt = provenance.read(package / arch / rpm['file'])
                verify_receipt(receipt, rpm, sources, inputs)
                outputs[rpm['file']] = {'sha256': rpm['sha256'], 'receipt': fingerprint(receipt)}
            build_key = fingerprint({'schema': 'inputs/v1', 'package': name, 'arch': arch,
                                     'recipe': manifest['recipe_hash'], 'bundle': lock['recipe'],
                                     'rpmx': manifest['rpmx'], 'policy': policy, 'inputs': inputs})
            exact = {'schema': 'build/v1', 'inputs': build_key, 'release': release,
                     'sources': sources, 'outputs': outputs, 'lock': lock_digest,
                     'view': fingerprint(manifest['view'])}
            accepted = read_json(package / arch / 'source-manifest.json')
            tests_key = fingerprint({'schema': 'tests/v2', 'arch': arch, 'outputs': outputs,
                                     'plan': manifest['acceptance_plans'][arch],
                                     'installed': acceptance.resolved_inputs(accepted['acceptance_evidence']),
                                     'test_roots': tests, 'profile': manifest['test_profile'],
                                     'repository': state['repositories'][arch], 'policy': policy})
            targets[arch] = {'record': exact, 'digest': fingerprint(exact), 'tests': tests_key}
        records[name] = targets
    return {'schema': 'audit/v1', 'packages': records}
