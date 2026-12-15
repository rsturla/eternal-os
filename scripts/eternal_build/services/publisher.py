"""Publish a complete repository under an immutable prefix, then switch one pointer."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import time

from eternal_build.adapters.repository import digest
from eternal_build.evidence.generation import canonical
from eternal_build.planner.graph import ARCHES
from eternal_build.services.rolling import inventory


def manifest(root: Path, commit: str, tree: str, parent: str | None) -> dict:
    state = json.loads((root / 'build-state.json').read_bytes())
    if (state['commit'], state['tree']) != (commit, tree):
        raise ValueError('repository differs from the confirmed commit or tree')
    for arch in (*ARCHES, 'SRPMS'):
        directory = root / arch
        records = inventory(directory)
        if not records or {r[2] for r in records.values()} != {p.name for p in directory.glob('*.rpm')}:
            raise ValueError(f'incomplete RPM inventory for {arch}')
        for algorithm, expected, name in records.values():
            if digest(directory / name, algorithm) != expected:
                raise ValueError(f'incorrect RPM checksum: {arch}/{name}')
    files = {}
    for path in root.rglob('*'):
        if path.is_symlink():
            raise ValueError('repository contains a symlink')
        if path.is_file():
            files[path.relative_to(root).as_posix()] = digest(path)
    return dict(commit=commit, tree=tree, parent=parent, files=files)


def publish(client, bucket, prefix, root, commit, tree, parent):
    """A retry uses the original parent, even after a lost acknowledgement."""
    from botocore.exceptions import HTTPClientError, IncompleteReadError  # type: ignore[import]

    document = manifest(root, commit, tree, parent)
    # SDK request retries do not cover interruptions while reading a response
    # body. Replay the same immutable manifest, including the expected parent.
    for delay in (1, 3, None):
        try:
            return _upload(client, bucket, prefix, root, document)
        except (HTTPClientError, IncompleteReadError):
            if delay is None:
                raise
            time.sleep(delay)


def _upload(client, bucket, prefix, root, document):
    parent = document['parent']
    data = canonical(document)
    generation = hashlib.sha256(data).hexdigest()
    pointer = dict(generation=generation, commit=document['commit'], tree=document['tree'], parent=parent)
    current = f'{prefix}/current.json'

    def read_pointer():
        try:
            response = client.get_object(Bucket=bucket, Key=current)
        except client.exceptions.NoSuchKey:
            return None, None
        return json.loads(response['Body'].read()), response['ETag']

    def put(key, body, **condition):
        try:
            client.put_object(Bucket=bucket, Key=key, Body=body, **condition)
        except client.exceptions.ClientError as error:
            if error.response['ResponseMetadata']['HTTPStatusCode'] != 412:
                raise
            # An earlier attempt or a concurrent publisher wrote this key.
            # Both cases require checking the stored bytes.

    def store(name, body, expected):
        key = f'{prefix}/generations/{generation}/{name}'
        put(key, body, IfNoneMatch='*')
        stream = client.get_object(Bucket=bucket, Key=key)['Body']
        with stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
                raise ValueError(f'uploaded object failed verification: {name}')

    def upload(name):
        with (root / name).open('rb') as body:
            store('rolling/' + name, body, document['files'][name])

    previous, etag = read_pointer()
    if previous != pointer and (previous['generation'] if previous else None) != parent:
        raise ValueError('publication parent changed')
    with ThreadPoolExecutor(max_workers=6) as workers:
        list(workers.map(upload, document['files']))
    store('manifest.json', data, generation)
    if previous != pointer:
        condition = {'IfMatch': etag} if previous else {'IfNoneMatch': '*'}
        put(current, canonical(pointer), CacheControl='no-store', **condition)
        if read_pointer()[0] != pointer:
            raise ValueError('another publisher advanced the pointer')
    return generation
