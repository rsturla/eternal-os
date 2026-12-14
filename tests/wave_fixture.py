"""Native test inputs. Only immutable RPM payloads survive between tool resolutions."""

import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess


def digest(path, algorithm='sha256'):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, algorithm).hexdigest()


def mirror(record, arch, cas, destination):
    """Build a local repository from the exact build and test closures of wave-a."""
    if record['target'] != arch or not record['payloads']:
        raise ValueError('empty or foreign fixture tool lock')
    repository = destination / arch
    repository.mkdir(parents=True)
    for item in sorted(set(record['payloads'])):
        if not re.fullmatch(r'sha512:[a-f0-9]{128}|sha256:[a-f0-9]{64}', item):
            raise ValueError('invalid fixture tool checksum')
        algorithm, checksum = item.split(':')
        source = cas / algorithm / checksum
        if source.is_symlink() or digest(source, algorithm) != checksum:
            raise ValueError(f'fixture tool checksum mismatch: {item}')
        shutil.copyfile(source, repository / f'{checksum}.rpm')
    subprocess.run(['createrepo_c', '--quiet', repository], check=True)


def tools(project, resolve, arch, rpmx, empty, directory):
    """Re-resolve against live metadata, with a fresh root cache on every run."""
    output = project / '.work/resolve'
    cas = project / '.work/cache/cas'
    saved = directory / 'payloads'
    if saved.exists():
        for path in saved.glob('*/*'):
            if path.parent.name in ('sha256', 'sha512') and not path.is_symlink() and path.is_file():
                if digest(path, path.parent.name) == path.name:
                    target = cas / path.parent.name / path.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, target)
    failure = resolve(rpmx, project / 'packages/wave-a/package.yaml',
                      arch, (empty / 'rolling').as_uri(), cas, output, 100)
    if failure is not None:
        raise RuntimeError(f'cannot resolve native fixture tools: {failure}')
    record = json.loads((output / 'inputs' / f'{arch}.json').read_text())
    payloads = sorted(set(record['payloads']))
    key = hashlib.sha256(json.dumps(payloads).encode()).hexdigest()
    destination = directory / 'mirror' / key
    if destination.exists():
        shutil.rmtree(destination)
    mirror(record, arch, cas, destination)
    if saved.exists():
        shutil.rmtree(saved)
    for item in payloads:
        path = Path(*item.split(':'))
        (saved / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(cas / path, saved / path)
    print(f'Native tool mirror: {len(payloads)} verified RPMs', flush=True)
    return destination
