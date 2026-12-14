"""List or verify the current snapshot's local metadata files."""

from pathlib import Path
import re
import xml.etree.ElementTree as ET

from eternal_build.adapters import repository


def metadata_files(index):
    root = ET.parse(index).getroot()
    if root.tag != '{http://linux.duke.edu/metadata/repo}repomd':
        raise ValueError(f'invalid repository index: {index}')
    supported = {
        'primary', 'filelists', 'other',
        'primary_db', 'filelists_db', 'other_db',
        'primary_zck', 'filelists_zck', 'other_zck',
        'group', 'group_gz', 'group_zck', 'updateinfo', 'updateinfo_zck',
    }
    seen = set()
    records = []
    for record in root.findall('{*}data'):
        kind = record.get('type')
        if kind not in supported:
            raise ValueError(f'unsupported metadata type {kind!r}; refusing to discard it')
        if kind in seen:
            raise ValueError(f'duplicate metadata type: {kind}')
        seen.add(kind)
        location = record.find('{*}location')
        href = location.get('href', '') if location is not None else ''
        if not re.fullmatch(r'repodata/[A-Za-z0-9][A-Za-z0-9_.+-]*', href):
            raise ValueError(f'unsupported metadata location: {href!r}')
        if href in {'repodata/repomd.xml', 'repodata/repomd.xml.asc'}:
            raise ValueError(f'metadata cannot overwrite the index or signature: {href}')
        checksum = record.find('{*}checksum')
        algorithm = checksum.get('type') if checksum is not None else None
        if checksum is None or algorithm not in {'sha256', 'sha512'}:
            raise ValueError(f'unsupported metadata checksum: {algorithm!r}')
        # The merge regenerates package XML and omits derived caches.
        if not kind.endswith(('_db', '_zck')):
            records.append((kind, href, algorithm, checksum.text or ''))
    if not {'primary', 'filelists', 'other'} <= seen:
        raise ValueError(f'missing primary, filelists or other metadata: {index}')
    if 'group_zck' in seen and not {'group', 'group_gz'} & seen:
        raise ValueError('group metadata requires a non-zchunk copy')
    if 'updateinfo_zck' in seen and 'updateinfo' not in seen:
        raise ValueError('updateinfo metadata requires a non-zchunk copy')
    return records


def verify(index: Path) -> None:
    for _, href, algorithm, expected in metadata_files(index):
        if repository.digest(index.parent.parent / href, algorithm) != expected.strip():
            raise ValueError(f'incorrect metadata checksum: {href}')


def snapshot(base: str, directory: Path, key: Path | None) -> None:
    """Fetch one rolling index and its exact metadata, never the RPM payloads."""
    index = directory / 'repodata/repomd.xml'
    index.parent.mkdir(parents=True)
    url = base.rstrip('/') + '/repodata/repomd.xml'
    index.write_bytes(repository.read_remote(url, lambda stream: stream.read()))
    if key:
        from eternal_build.evidence.generation import signature
        detached = repository.read_remote(url + '.asc', lambda stream: stream.read().decode())
        signature(index.read_bytes(), key.read_bytes(), detached)
        index.with_suffix('.xml.asc').write_text(detached)
    for kind, href, _, _ in metadata_files(index):
        if kind not in ('primary', 'filelists', 'other'):
            raise ValueError(f'unexpected rolling metadata: {kind}')
        data = repository.read_remote(base.rstrip('/') + '/' + href, lambda stream: stream.read())
        (directory / href).write_bytes(data)
    verify(index)
    for package in repository.primary(directory):
        location = package.find('{*}location')
        if (location is None or set(location.attrib) != {'href'}
                or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.+~-]*[.]rpm', location.get('href', ''))):
            raise ValueError('expected a repository-local RPM filename')
