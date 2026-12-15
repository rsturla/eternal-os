"""Recheck one returned target against independently supplied build inputs."""

import json
from pathlib import Path

from eternal_build.adapters import repository
from eternal_build.adapters.storage import read_json
from eternal_build.domain.requests import VerifyNative
from eternal_build.services import artifacts
from eternal_build.services.native_batch import checked_source, read_batch


def verify(args: VerifyNative) -> dict[str, str]:
    batch = read_batch(args)
    name, arch = args.package, batch.arch
    bundle = args.inputs / name / 'bundle'
    state = read_json(args.state)
    data = checked_source(batch, name, bundle, state)
    source = batch.sources[name]
    target = data['targets'][arch]
    lock = bundle / 'inputs' / f'{arch}.json'
    artifacts.verify_file(lock, target['inputs'])
    inputs = read_json(lock)['inputs']

    directory = args.output / name / arch
    reference = directory / 'target.json'
    manifest = directory / 'source-manifest.json'
    if any(path.is_symlink() for path in (directory.parent, directory, reference, manifest)):
        raise ValueError('unexpected link in native result')
    expected = {'schema': 'native-result/v1', 'batch': args.expected, 'name': name,
                'arch': arch, 'source': source, 'manifest': artifacts.digest(manifest)}
    if read_json(reference) != expected:
        raise ValueError('native result does not match assigned batch')
    record = read_json(manifest)
    if (record.get('schema') != 1 or record.get('source_manifest') != source
            or record.get('acceptance') != 'pending' or record.get('view') != data['view']
            or record.get('locked') != target.get('locked')
            or record.get('consumed') != target.get('consumed', [])):
        raise ValueError('native result does not match source inputs')
    repository.checked_binaries(directory, name, arch)
    sources = {item['file'] for item in data['sources']}
    actual = [check_rpm(directory / filename, args.rpmx, arch, sources, inputs)
              for filename in record['binaries']]
    planned = state['catalog'][name]['targets'][arch]['outputs']
    if sorted(actual) != sorted(item['name'] for item in planned):
        raise ValueError('binary inventory differs from the planned outputs')
    batch.check_lease()
    return {'name': name, 'platform': arch, 'source': source, 'receipt': artifacts.digest(reference)}


def check_rpm(path: Path, rpmx: str, arch: str, sources: set[str], inputs: dict) -> str:
    header = repository.capture('rpm', '-qp', '--qf', '%{NAME}\\n%{ARCH}\\n%{SOURCERPM}\\n', path).splitlines()
    if len(header) != 3 or header[1] not in (arch, 'noarch') or header[2] not in sources:
        raise ValueError(f'unexpected binary architecture or source: {path.name}')
    receipt = json.loads(repository.capture(rpmx, 'provenance', path))
    artifacts.verify_build_receipt(path, receipt, inputs)
    return header[0]


def run(args: VerifyNative) -> None:
    print(json.dumps(verify(args), sort_keys=True))
