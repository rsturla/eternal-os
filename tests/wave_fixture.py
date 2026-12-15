"""Native test inputs. Only immutable RPM payloads survive between tool resolutions."""

import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess

BASELINE_RELEASE = 100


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
                      arch, (empty / 'rolling').as_uri(), cas, output, BASELINE_RELEASE)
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


def identity(project, arch, rpmx, packages):
    # The generated tree includes scripts, the rpmx pin, recipes, fixture
    # sources and both profiles (including the resolved toolset digest).
    tree = subprocess.check_output(['git', 'rev-parse', 'HEAD^{tree}'], cwd=project, text=True).strip()
    return {'tree': tree, 'arch': arch, 'rpmx': digest(Path(shutil.which(rpmx))),
            'release': BASELINE_RELEASE, 'packages': list(packages)}


def inventory(root):
    files = {}
    if root.is_symlink() or not root.is_dir():
        raise ValueError('invalid fixture cache')
    for item in root.rglob('*'):
        if item.is_symlink() or not (item.is_dir() or item.is_file()):
            raise ValueError('unexpected fixture cache entry')
        if item.is_file():
            files[item.relative_to(root).as_posix()] = digest(item)
    return files


def restore(directory, work, key, load_state):
    """Ignore incomplete or damaged cache entries. The planner rechecks every RPM."""
    source = directory / 'work'
    try:
        manifest = json.loads((directory / 'manifest.json').read_bytes())
        if not isinstance(manifest, dict) or manifest.get('inputs') != key:
            return False
        if manifest.get('files') != inventory(source):
            return False
        state = load_state(source / 'transaction/state.json')
        if state['tree'] != key['tree'] or state['arches'] != [key['arch']] or state['pending']:
            return False
        if state['build_release'] != key['release'] or sorted(state['builds']) != sorted(key['packages']):
            return False
        if any(state['builds'][name]['wave'] != wave for wave, name in enumerate(key['packages'])):
            return False
    except (KeyError, TypeError, OSError, ValueError):
        return False
    shutil.copytree(source, work)
    return True


def save(directory, work, key):
    """Retain settled evidence and outputs, omitting the per-wave input archives."""
    if directory.exists():
        shutil.rmtree(directory)
    output = directory / 'work'
    shutil.copytree(work / 'transaction', output / 'transaction')
    for item in (work / 'artifacts').iterdir():
        if item.name.startswith(('source-w', 'binary-w')):
            shutil.copytree(item, output / 'artifacts' / item.name)
    manifest = {'inputs': key, 'files': inventory(output)}
    (directory / 'manifest.json').write_text(json.dumps(manifest, sort_keys=True))


def abi_recipes(project, fixture):
    """Create two shared libraries, a client and an unrelated data package."""
    import yaml

    packages = project / 'packages'
    for name, source, requires in [('abi-a', 'a.c', []), ('abi-b', 'b.c', ['abi-a', 'abi-a-devel']),
                                   ('abi-app', 'app.c', ['abi-b']), ('abi-unrelated', None, [])]:
        files = packages / name / 'files'
        files.mkdir(parents=True)
        if source:
            shutil.copy2(fixture / 'abi' / source, files)
        shutil.copy2(fixture / 'abi/build.sh', files)
        shutil.copy2(fixture.parents[2] / 'LICENSE', files)
        pipeline = f'sh build.sh {name}\ninstall -Dm644 LICENSE "$STAGE/usr/share/licenses/{name}/LICENSE"'
        template = {
            'schema': 2,
            'package': {'name': name, 'version': '1', 'release': 1,
                        'summary': 'Dependency wave fixture', 'license': 'MIT'},
            'context': 'files',
            'build': {'root': {'profile': '../../profiles/bootstrap.profile.yaml'},
                      'packages': ['gcc-16-default', *requires], 'pipeline': [{'runs': pipeline}]},
        }
        output = {'name': name, 'files': {'license': [f'/usr/share/licenses/{name}/LICENSE']}}
        if name == 'abi-app':
            output['tests'] = [{'name': 'installed-client', 'packages': ['diffutils'],
                                'script': 'abi-app > result && abi-app | cmp - result'}]
        template['outputs'] = [output]
        if name == 'abi-a':
            license_path = '/usr/share/licenses/abi-a-devel/LICENSE'
            template['outputs'].append({'name': 'abi-a-devel', 'summary': 'A development header',
                                        'files': {'include': ['/usr/include/fixture-a.h', license_path],
                                                  'license': [license_path]}})
        (files.parent / 'package.yaml').write_text(yaml.safe_dump(template, sort_keys=False))


def client_command(fixture, arch, tools, work, expected):
    """Use the same pinned DNF5 image as the native resolver, offline."""
    import yaml

    image = yaml.safe_load((fixture / 'profile.yaml').read_text())['builder']['image']
    candidate = work / 'rolling' / arch
    shutil.copy2(fixture / "abi/install.sh", work / "install.sh")
    # SELinux z shares repository labels across workers. Z isolates the private script copy.
    return ('podman', 'run', '--rm', '--network=none',
            '-v', f'{Path(tools) / arch}:/tools:ro,z',
            '-v', f'{candidate}:/candidate:ro,z',
            '-v', f'{work}/install.sh:/install.sh:ro,Z',
            image, 'sh', '/install.sh', expected, 2 if work.name == 'cascade' else 1)


def abi_result(work, arch, planner):
    """Check the actual sealed RPM bytes, including those retained from G0."""
    state = json.loads((work / 'transaction/state.json').read_text())
    check_linkage(state, arch, 2 if work.name == 'cascade' else 1)
    repository = work / 'rolling' / arch
    packages = {}
    for record in planner.baseline_packages(repository):
        algorithm, checksum = record['checksum'].split(':')
        if digest(repository / record['url'], algorithm) != checksum or record['name'] in packages:
            raise ValueError(f"invalid sealed RPM: {record['name']}")
        packages[record['name']] = record['checksum']
    archives = list((work / 'artifacts').glob('prepared-*/inputs/*.tar.gz'))
    input_bytes = sum(path.stat().st_size for path in archives)
    # Keep locks and receipts. The compiler archives alone exceed 1 GB per run.
    for path in archives:
        path.unlink()
    return {'waves': {name: build['wave'] for name, build in state['builds'].items()},
            'inventory': packages, 'build_count': len(state['builds']),
            'worker_input_bytes': input_bytes}


def check_linkage(state, arch, major):
    """Verify the SONAME edges recorded from the real ELF files."""
    objects = {path: obj for build in state['builds'].values()
               for rpm in build['targets'][arch]['rpms'] for path, obj in rpm['objects'].items()}
    for letter in ('a', 'b'):
        if 'abi-' + letter not in state['builds']:
            continue
        name = f'libfixture-{letter}.so.{major}'
        path = '/usr/lib64/' + name
        if path not in objects or objects[path]['soname'] != name:
            raise ValueError(f'incorrect SONAME for {path}')
    if 'abi-app' in state['builds'] and '/usr/bin/abi-app' not in objects:
        raise ValueError('missing client ELF evidence')
    for consumer, provider in [(f'/usr/lib64/libfixture-b.so.{major}', 'a'), ('/usr/bin/abi-app', 'b')]:
        if consumer in objects and f'libfixture-{provider}.so.{major}' not in objects[consumer]['needed']:
            raise ValueError(f'missing library dependency for {consumer}')
