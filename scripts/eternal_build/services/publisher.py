"""Publish a complete repository under an immutable prefix, then switch one pointer."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from eternal_build.adapters import github
from eternal_build.adapters.repository import digest
from eternal_build.domain.requests import Release
from eternal_build.evidence.generation import canonical
from eternal_build.planner.graph import ARCHES
from eternal_build.services import integration, publication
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


def publish(client, bucket, prefix, root, commit, tree, parent, *, accepted=None):
    """A retry uses the original parent, even after a lost acknowledgement."""
    from botocore.exceptions import HTTPClientError, IncompleteReadError  # type: ignore[import]

    document = manifest(root, commit, tree, parent)
    document['accepted'] = accepted
    # SDK request retries do not cover interruptions while reading a response
    # body. Replay the same immutable manifest, including the expected parent.
    for delay in (1, 3, None):
        try:
            return _upload(client, bucket, prefix, root, document)
        except (HTTPClientError, IncompleteReadError):
            if delay is None:
                raise
            time.sleep(delay)


def read_pointer(client, bucket, current):
    try:
        response = client.get_object(Bucket=bucket, Key=current)
    except client.exceptions.NoSuchKey:
        return None, None
    return json.loads(response['Body'].read()), response['ETag']


def _upload(client, bucket, prefix, root, document):
    parent = document['parent']
    data = canonical(document)
    generation = hashlib.sha256(data).hexdigest()
    pointer = {key: value for key, value in document.items() if key != 'files'}
    pointer['generation'] = generation
    current = f'{prefix}/current.json'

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

    previous, etag = read_pointer(client, bucket, current)
    if previous != pointer and (previous['generation'] if previous else None) != parent:
        raise ValueError('publication parent changed')
    with ThreadPoolExecutor(max_workers=6) as workers:
        list(workers.map(upload, document['files']))
    store('manifest.json', data, generation)
    if previous != pointer:
        condition = {'IfMatch': etag} if previous else {'IfNoneMatch': '*'}
        put(current, canonical(pointer), CacheControl='no-store', **condition)
        if read_pointer(client, bucket, current)[0] != pointer:
            raise ValueError('another publisher advanced the pointer')
    return generation


def restore(client, bucket, prefix, pointer, root):
    """Pin once. Every subsequent read uses the same immutable generation."""
    generation = pointer['generation']
    base = f'{prefix}/generations/{generation}'
    raw = client.get_object(Bucket=bucket, Key=base + '/manifest.json')['Body'].read()
    if hashlib.sha256(raw).hexdigest() != generation:
        raise ValueError('incorrect generation manifest')
    document = json.loads(raw)
    files = document.pop('files')
    if dict(document, generation=generation) != pointer:
        raise ValueError('pointer differs from manifest')

    def fetch(name):
        path = root / 'rolling' / name
        if not path.resolve().is_relative_to((root / 'rolling').resolve()):
            raise ValueError('unsafe generation path')
        path.parent.mkdir(parents=True, exist_ok=True)
        stream = client.get_object(Bucket=bucket, Key=f'{base}/rolling/{name}')['Body']
        with stream, path.open('xb') as output:
            shutil.copyfileobj(stream, output)
        if digest(path) != files[name]:
            raise ValueError(f'incorrect generation object: {name}')

    with ThreadPoolExecutor(max_workers=6) as workers:
        list(workers.map(fetch, files))


def download_candidate(item, directory):
    artifact = github.api(f"actions/artifacts/{item['id']}")
    if artifact['digest'] != item['digest'] or artifact['workflow_run']['id'] != item['run']:
        raise ValueError('confirmed candidate changed')
    github.download(item['run'], 'release-candidate', directory, {item['run']: [artifact]})
    if digest(directory / 'state.json') != item['state']:
        raise ValueError('confirmed transaction changed')


def drain(client, bucket, prefix, state, seed_url):
    """Publish only the confirmed backlog, oldest first, without touching public rolling."""
    pending = state['unpublished']
    if not pending:
        return
    pointer, _ = read_pointer(client, bucket, prefix + '/current.json')
    if any(child['parent'] != previous['digest'] for previous, child in zip(pending, pending[1:])):
        raise ValueError('non-contiguous confirmed generations')
    if pointer:
        for index, item in enumerate(pending):
            if pointer['accepted'] == item['digest']:
                if (pointer['commit'], pointer['tree']) != (item['commit'], item['tree']):
                    raise ValueError('confirmed generation identity changed')
                pending = pending[index + 1:]
                break
        if not pending:
            return
        if pointer['accepted'] != pending[0]['parent']:
            raise ValueError('staging pointer is not the expected integrated parent')
    elif (pending[0]['parent'] != state['published']['manifest']
          or integration.published(seed_url + '/rolling') != state['published']):
        raise ValueError('initial repository differs from the pinned baseline')

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        parent = None
        if pointer:
            restore(client, bucket, prefix, pointer, root)
            seed_url = root.as_uri()
            parent = pointer['generation']
        for item in pending:
            integration.git('merge-base', '--is-ancestor', item['commit'], state['commit'])
            if integration.git('rev-parse', item['commit'] + '^{tree}') != item['tree']:
                raise ValueError('confirmed tree differs from Git')
            site = root / item['commit']
            candidate = site / 'candidate'
            download_candidate(item, candidate)
            packages = site / 'packages'
            args = Release(candidate=candidate, source_sha=item['source'], base_url=seed_url, output=packages)
            publication.prepare_release(args, revision=item['commit'])
            subprocess.run(['scripts/publish-repo.sh', '--packages', packages, '--output', site], check=True)
            shutil.rmtree(packages)
            parent = publish(client, bucket, prefix, site / 'rolling', item['commit'], item['tree'],
                             parent, accepted=item['digest'])
            print(f"Published {item['commit']} as {parent}", flush=True)
            seed_url = site.as_uri()


def staging_client():
    import boto3  # type: ignore[import]
    from botocore.config import Config  # type: ignore[import]

    bucket = os.environ['R2_STAGING_BUCKET']
    if bucket != 'eternal-build-staging':
        raise ValueError('expected the private staging bucket')
    client = boto3.client('s3', region_name='auto', endpoint_url=os.environ['AWS_ENDPOINT_URL'],
                          aws_access_key_id=os.environ.pop('AWS_ACCESS_KEY_ID'),
                          aws_secret_access_key=os.environ.pop('AWS_SECRET_ACCESS_KEY'),
                          config=Config(retries={'mode': 'standard', 'total_max_attempts': 5}))
    return client, bucket


if __name__ == '__main__':
    confirmed = integration.read()['state']
    storage, name = staging_client()
    drain(storage, name, 'confirmed', confirmed, os.environ['PACKAGES_BASE_URL'])
