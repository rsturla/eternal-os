"""Inspect and assemble the RPM repositories shared by planners and workers."""

import argparse
import gzip
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


from .elf import parse
from .impact import dynamic_interface, remember, shared_library
from .fingerprints import archive_fingerprint, dependency_contract
from .graph import architectures
from .model import Candidate, Transaction

ROOT = Path(__file__).resolve().parents[2]
RPMX = os.environ.get('RPMX', 'rpmx')
_PROVENANCE_SPEC = importlib.util.spec_from_file_location('build_provenance', ROOT / 'scripts/build-provenance.py')
if _PROVENANCE_SPEC is None or _PROVENANCE_SPEC.loader is None:
    raise ImportError("cannot load provenance helper")
provenance = importlib.util.module_from_spec(_PROVENANCE_SPEC)
_PROVENANCE_SPEC.loader.exec_module(provenance)


def run(*args):
    subprocess.run([str(arg) for arg in args], check=True, stdout=sys.stderr)


def capture(*args):
    return subprocess.check_output([str(arg) for arg in args], text=True)


def digest(path, algorithm='sha256'):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, algorithm).hexdigest()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, sort_keys=True, indent=2) + '\n')
    temporary.replace(path)


def load_state(path: Path) -> Transaction:
    return json.loads(path.read_text())


def primary(repository):
    index = ET.parse(repository / 'repodata/repomd.xml')
    href = index.find("{*}data[@type='primary']/{*}location").get('href')
    path = repository / href
    data = path.read_bytes()
    return ET.fromstring(gzip.decompress(data) if data[:2] == b'\x1f\x8b' else data)


def source_name(filename):
    if not filename or not filename.endswith('.src.rpm'):
        raise ValueError(f'missing source identity: {filename}')
    return filename[:-8].rsplit('-', 2)[0]


def open_url(url):
    request = urllib.request.Request(url, headers={'User-Agent': 'eternal-package-builder/1'})
    return urllib.request.urlopen(request, timeout=120)


def read_remote(url, consume):
    """Retry a complete GET, including failures while reading its response."""
    for delay in (15, 45, None):
        try:
            with open_url(url) as response:
                return consume(response)
        except (urllib.error.URLError, ConnectionError, TimeoutError, http.client.IncompleteRead) as error:
            if isinstance(error, urllib.error.HTTPError):
                retryable = error.code in (408, 429, 500, 502, 503, 504)
                error.close()
            elif isinstance(error, urllib.error.URLError):
                retryable = isinstance(error.reason, (ConnectionError, TimeoutError)) or (
                    isinstance(error.reason, socket.gaierror) and error.reason.errno == socket.EAI_AGAIN)
            else:
                retryable = True
            if not retryable or delay is None:
                raise
            print(f'Repository download failed; retrying in {delay}s: {error}', file=sys.stderr, flush=True)
            time.sleep(delay)


def baseline_packages(repository):
    records = []
    for package in primary(repository):
        version = package.find('{*}version')
        location = package.find('{*}location')
        href = location.get('href')
        base = location.get('{http://www.w3.org/XML/1998/namespace}base', '')
        checksum = package.find('{*}checksum')
        records.append({
            'name': package.findtext('{*}name'),
            'source': source_name(package.findtext('{*}format/{*}sourcerpm')),
            'provides': [entry.get('name') for entry in package.findall('{*}format/{*}provides/{*}entry')],
            'requires': [entry.get('name') for entry in package.findall('{*}format/{*}requires/{*}entry')],
            'url': urllib.parse.urljoin(base.rstrip('/') + '/', href) if base else href,
            'checksum': f'{checksum.get("type")}:{checksum.text}',
            **({'evr': [version.get('epoch', '0'), version.get('ver'), version.get('rel')]} if version is not None else {}),
        })
    return records


def elf_report(path: Path) -> str | None:
    # Never load or execute a library from an RPM. A missing reader, warnings
    # or unexpected output must retain the original file digest.
    try:
        report = subprocess.run(['readelf', '-W', '--file-header', '--dyn-syms', '--dynamic', '--version-info', path],
                                env={**os.environ, 'LC_ALL': 'C'}, capture_output=True, text=True)
    except (OSError, UnicodeError):
        return None
    if report.returncode or report.stderr:
        return None
    return report.stdout


def library_interface(path: Path) -> str | None:
    report = elf_report(path)
    return dynamic_interface(report) if report else None


def payload_interfaces(path, names):
    if not names:
        return {}, {}, {}
    result, exports, objects = {}, {}, {}
    complete = True
    with path.open('rb') as source, subprocess.Popen(
            ['rpm2archive', '-n', '-'], stdin=source, stdout=subprocess.PIPE) as process:
        with tarfile.open(fileobj=process.stdout, mode='r|') as payload:
            for entry in payload:
                name = '/' + entry.name.removeprefix('./').lstrip('/')
                if name not in names or not entry.isfile():
                    continue
                stream = payload.extractfile(entry)
                if name.endswith('.a'):
                    result[name] = archive_fingerprint(stream)
                    continue
                header = stream.read(18)
                if not header.startswith(b'\x7fELF'):
                    continue
                if header[16:18] in (b'\x01\x00', b'\x00\x01'):  # ET_REL
                    continue
                with tempfile.NamedTemporaryFile() as library:
                    library.write(header)
                    shutil.copyfileobj(stream, library)
                    library.flush()
                    report = elf_report(Path(library.name))
                    if report and 'There is no dynamic section in this file.' in report:
                        continue
                    obj = parse(report) if report else None
                    if obj is None:
                        complete = False
                        continue
                    objects[name] = obj
                    if shared_library(name) and obj['soname'] and obj['exports']:
                        exports[name] = dynamic_interface(report)
        # Consume tar padding before waiting for the producer.
        process.stdout.read()
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, process.args)
    return result, exports, objects if complete else None


def inspect_rpm(path: Path) -> Candidate:
    def query(format):
        return capture('rpm', '-qp', '--qf', format, path).splitlines()
    name, source, arch = query('%{NAME}\n%{SOURCERPM}\n%{ARCH}\n')
    evr = query('%{EPOCHNUM}\n%{VERSION}\n%{RELEASE}\n')
    provides = query('[%{PROVIDENAME}\n]')
    # A library, a compiler executable and a generator module can all
    # change consumer output. Keep one inventory so exclusions apply once.
    payload = []
    files = [shlex.split(line) for line in capture('rpm', '-qp', '--dump', path).splitlines()
             if not line.startswith(('/usr/share/sbom/', '/usr/share/rpmx/buildinfo/'))]
    archives, exports, objects = payload_interfaces(path, {row[0] for row in files})
    for fields in files:
        filename = fields[0]
        payload.append([filename, archives.get(filename, fields[3]), fields[4], fields[-1]])
    record: Candidate = {'name': name, 'source': source_name(source), 'arch': arch, 'evr': evr,
            'provides': provides, 'requires': query('[%{REQUIRENAME}\n]'),
            'contract': dependency_contract(query, evr), 'exports': exports,
            'payload': sorted(payload), 'sha512': digest(path, 'sha512'), 'sha256': digest(path), 'file': path.name}
    if objects is not None:
        record['objects'] = objects
    return record


def baseline_rpm(entry, directory):
    algorithm, expected = entry['checksum'].split(':', 1)
    path = directory / (expected + '.rpm')
    if not path.exists():
        def acquire(response):
            with tempfile.TemporaryDirectory(prefix='.download-', dir=directory) as temporary:
                staged = Path(temporary) / 'package.rpm'
                with staged.open('wb') as output:
                    shutil.copyfileobj(response, output)
                length = response.headers.get('Content-Length')
                if length is not None and staged.stat().st_size != int(length):
                    raise http.client.IncompleteRead(b'', int(length) - staged.stat().st_size)
                if digest(staged, algorithm) != expected:
                    raise ValueError(f'published package checksum mismatch: {entry["url"]}')
                staged.replace(path)
        read_remote(entry['url'], acquire)
        return path
    if digest(path, algorithm) != expected:
        raise ValueError(f'published package checksum mismatch: {entry["url"]}')
    return path


def verify_repairs(state: Transaction, artifacts: Path, requirements=None) -> None:
    """Verify exact candidate bytes and unchanged baseline before acceptance."""
    requirements = provenance.load() if requirements is None else requirements
    if not requirements:
        return
    with tempfile.TemporaryDirectory(prefix='eternal-repair-gate-') as temporary:
        for arch in architectures(state):
            replaced = set()
            for package, build in state['builds'].items():
                # Promotion and queue stage into the canonical package layout;
                # native workers still use their wave artifact directories.
                directory = artifacts / package / arch
                if not directory.exists():
                    directory = binary_directory(artifacts, package, arch, build['wave'])
                for rpm in build['targets'][arch]['rpms']:
                    path = directory / rpm['file']
                    if digest(path) != rpm['sha256']:
                        raise ValueError(f'changed repair candidate: {path}')
                    provenance.verify(path, requirements, arch)
                    replaced.add(rpm['source'])
            for entry in state['baseline'][arch]:
                if entry['source'] not in replaced:
                    provenance.verify(baseline_rpm(entry, Path(temporary)), requirements, arch)


def baseline_interface(state: Transaction, package: str, arch: str, directory: Path) -> str:
    records = []
    sources = state['catalog'][package]['targets'][arch]['sources']
    for entry in state['baseline'][arch]:
        if entry['source'] not in sources:
            continue
        path = baseline_rpm(entry, directory)
        records.append(inspect_rpm(path))
    return remember(state, package, records)


def snapshot_key(state: Transaction) -> str:
    """Bind rpmx's repository URL to immutable input bytes, even at the same EVR."""
    identity = {
        'tree': state['tree'],
        'release': state['build_release'] + state['wave'],
        'arches': list(architectures(state)),
        'recipes': {name: entry['hash'] for name, entry in state['catalog'].items()},
        'baseline': state['baseline'],
        'candidates': {name: {arch: {rpm['file']: rpm['sha256'] for rpm in target['rpms']}
                              for arch, target in build['targets'].items()}
                       for name, build in state['builds'].items()},
    }
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def snapshot_digest(repository: Path, identity: str) -> str:
    """Bind the complete staged contents to the transaction, without following links."""
    if not stat.S_ISDIR(repository.lstat().st_mode):
        raise ValueError(f'invalid snapshot directory: {repository}')
    files = {}
    for path in sorted(repository.rglob('*')):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if not stat.S_ISREG(mode):
            raise ValueError(f'invalid snapshot entry: {path}')
        files[str(path.relative_to(repository))] = digest(path)
    if not files:
        raise ValueError('empty frozen repository')
    return hashlib.sha256(json.dumps([identity, files], sort_keys=True).encode()).hexdigest()


def frozen_view(state: Transaction, path: Path, artifacts: Path, cache: Path,
                expected: str | None = None) -> Path:
    """Only a coordinator digest or a freshly assembled view can establish trust."""
    root = cache.resolve().parent / 'transactions'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError(f'unsafe transaction cache: {root}')
    identity = snapshot_key(state)

    def checked(key: str) -> Path:
        repository = root / key
        if snapshot_digest(repository, identity) != key:
            raise ValueError(f'frozen repository contents changed: {repository}')
        return repository

    if expected is not None:
        if len(expected) != 64 or any(c not in '0123456789abcdef' for c in expected):
            raise ValueError('invalid frozen repository identity')
        if os.path.lexists(root / expected):
            return checked(expected)
    # A fresh worker assembles from verified inputs and checks the selected locks.
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        output = Path(temporary) / 'repository'
        output.mkdir(mode=0o700)
        view(argparse.Namespace(state=path, artifacts=artifacts, output=output), state=state, frozen=True)
        key = snapshot_digest(output, identity)
        destination = root / key
        try:
            output.rename(destination)
        except OSError:
            if not os.path.lexists(destination):
                raise
            return checked(key)
        return destination


def binary_directory(artifacts, package, arch, wave):
    return artifacts / f'binary-w{wave}-{package}-{arch}' / package / arch


def checked_binaries(directory, package, arch):
    record = json.loads((directory / 'source-manifest.json').read_text())
    if record['package'] != package or record['arch'] != arch or not record['binaries']:
        raise ValueError(f'invalid binary record: {directory}')
    if set(record['binaries']) != {path.name for path in directory.glob('*.rpm')}:
        raise ValueError(f'incomplete candidate: {directory}')
    for name, expected in record['binaries'].items():
        path = directory / name
        if Path(name).name != name or path.is_symlink() or digest(path) != expected:
            raise ValueError(f'candidate checksum mismatch: {path}')
    return record


def localise_repository(repository):
    """Make file-backed baseline entries portable within the snapshot.

    DNF escapes '+' in file:// xml:base locations but then opens the escaped
    filename literally. Use checksum filenames and the snapshot's own base.
    HTTP locations stay remote and retain their original URLs.
    """
    metadata = primary(repository)
    changed = False
    for entry in metadata:
        location = entry.find('{*}location')
        base = location.get('{http://www.w3.org/XML/1998/namespace}base', '')
        if not base.startswith('file:'):
            continue
        url = urllib.parse.urlparse(urllib.parse.urljoin(base.rstrip('/') + '/', location.get('href')))
        if url.netloc not in ('', 'localhost'):
            raise ValueError('file repository must be local')
        source = Path(urllib.parse.unquote(url.path))
        checksum = entry.find('{*}checksum')
        if digest(source, checksum.get('type')) != checksum.text:
            raise ValueError(f'local baseline checksum mismatch: {source}')
        filename = checksum.text + '.rpm'
        shutil.copy2(source, repository / filename)
        location.set('href', filename)
        location.attrib.pop('{http://www.w3.org/XML/1998/namespace}base')
        changed = True
    if changed:
        with tempfile.TemporaryDirectory(prefix='eternal-local-repo-') as temporary:
            xml = Path(temporary) / 'primary.xml'
            ET.register_namespace('', 'http://linux.duke.edu/metadata/common')
            ET.register_namespace('rpm', 'http://linux.duke.edu/metadata/rpm')
            ET.ElementTree(metadata).write(xml, encoding='utf-8', xml_declaration=True)
            run('modifyrepo_c', '--mdtype', 'primary', '--compress', '--compress-type=gz',
                '--unique-md-filenames', xml, repository / 'repodata')


def stamp_index(repository: Path, release: int) -> None:
    """Replace wall time from mergerepo_c and modifyrepo_c in the local index."""
    index = repository / 'repodata/repomd.xml'
    # Keep namespace prefixes and referenced metadata checksums byte-for-byte.
    data = re.sub(rb'(<(revision|timestamp)>)[0-9]+(</\2>)',
                  rb'\g<1>' + str(release).encode() + rb'\g<3>', index.read_bytes())
    index.write_bytes(data)


def view(args: argparse.Namespace, state: Transaction | None = None, *, frozen: bool = False) -> None:
    if state is None:
        state = load_state(args.state)
    spec = importlib.util.spec_from_file_location('filter_rolling', ROOT / 'scripts/filter-rolling.py')
    if spec is None or spec.loader is None:
        raise ImportError('cannot load repository filter')
    filtering = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(filtering)
    for arch in architectures(state):
        destination = args.output / arch
        if not state['builds']:
            shutil.copytree(args.state.parent / 'baseline' / arch, destination)
            localise_repository(destination)
            if frozen:
                stamp_index(destination, state['build_release'] + state['wave'])
            continue
        with tempfile.TemporaryDirectory(prefix='eternal-view-') as temporary:
            scratch = Path(temporary)
            pool = scratch / 'pool'
            pool.mkdir()
            replaced = set()
            for package, build in state['builds'].items():
                directory = binary_directory(args.artifacts, package, arch, build['wave'])
                record = checked_binaries(directory, package, arch)
                for rpm in build['targets'][arch]['rpms']:
                    source = directory / rpm['file']
                    if record['binaries'].get(rpm['file']) != rpm['sha256'] or (pool / source.name).exists():
                        raise ValueError(f'duplicate or changed candidate: {source}')
                    shutil.copy2(source, pool / source.name)
                    replaced.add(rpm['source'])
            run(RPMX, 'repo', '--rpms', pool, '--output', scratch / 'new')
            filtering.filter_repository(args.state.parent / 'baseline' / arch, scratch / 'old', replaced)
            run('mergerepo_c', '--all', '--repo', scratch / 'old', '--repo', scratch / 'new',
                '--outputdir', destination, '--no-database', '--nogroups', '--noupdateinfo', '--compress-type=gz')
            metadata = primary(destination)
            for entry in metadata:
                location = entry.find('{*}location')
                href = location.get('href')
                filename = Path(urllib.parse.unquote(href)).name
                if filename in {path.name for path in pool.iterdir()}:
                    location.set('href', filename)
                    location.attrib.pop('{http://www.w3.org/XML/1998/namespace}base', None)
            ET.register_namespace('', 'http://linux.duke.edu/metadata/common')
            ET.register_namespace('rpm', 'http://linux.duke.edu/metadata/rpm')
            xml = scratch / 'primary.xml'
            ET.ElementTree(metadata).write(xml, encoding='utf-8', xml_declaration=True)
            run('modifyrepo_c', '--mdtype', 'primary', '--compress', '--compress-type=gz',
                '--unique-md-filenames', xml, destination / 'repodata')
            for path in pool.iterdir():
                shutil.copy2(path, destination / path.name)
            localise_repository(destination)
            if frozen:
                stamp_index(destination, state['build_release'] + state['wave'])
