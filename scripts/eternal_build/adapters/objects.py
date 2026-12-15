"""Private staging storage. Every read is verified, including duplicate writes."""

from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from importlib import import_module
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import BinaryIO, Protocol


@dataclass(frozen=True)
class Object:
    sha256: str
    size: int

    def __post_init__(self):
        if (not isinstance(self.sha256, str) or not re.fullmatch('[0-9a-f]{64}', self.sha256)
                or type(self.size) is not int or self.size < 0):
            raise ValueError('invalid object reference')

    @property
    def key(self) -> str:
        return f'shadow/v1/sha256/{self.sha256}'


class Readable(Protocol):
    def open(self, ref: Object) -> BinaryIO: ...


class Store(Readable, Protocol):
    def create(self, ref: Object, source: BinaryIO) -> None: ...


def check(stream: BinaryIO, ref: Object, output: BinaryIO | None = None) -> None:
    size = 0
    digest = sha256()
    while chunk := stream.read(1024 * 1024):
        size += len(chunk)
        if size > ref.size:
            raise ValueError(f'oversized object {ref.key}')
        digest.update(chunk)
        if output is not None:
            output.write(chunk)
    if size != ref.size or digest.hexdigest() != ref.sha256:
        raise ValueError(f'corrupt object {ref.key}')


def put(store: Store, path: Path, expected: str) -> Object:
    with path.open('rb') as source:
        ref = Object(expected, os.fstat(source.fileno()).st_size)
        check(source, ref)
        source.seek(0)
        store.create(ref, source)
    # A successful PUT or a precondition failure alone proves nothing about bytes.
    with closing(store.open(ref)) as stream:
        check(stream, ref)
    return ref


def fetch(store: Readable, ref: Object, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        temporary = Path(directory) / 'content'
        with closing(store.open(ref)) as stream, temporary.open('xb') as output:
            check(stream, ref, output)
        os.link(temporary, path)


@dataclass(frozen=True)
class Local:
    root: Path

    def create(self, ref: Object, source: BinaryIO) -> None:
        path = self.root / ref.key
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as directory:
            temporary = Path(directory) / 'content'
            with temporary.open('xb') as target:
                shutil.copyfileobj(source, target)
                target.flush()
                os.fsync(target.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass

    def open(self, ref: Object) -> BinaryIO:
        return (self.root / ref.key).open('rb')


def endpoint(account: str, bucket: str) -> str:
    if (not re.fullmatch('[0-9a-f]{32}', account)
            or not re.fullmatch('[a-z0-9][a-z0-9-]{1,61}[a-z0-9]', bucket)):
        raise ValueError('expected a Cloudflare account ID and a staging bucket name')
    return f'{account}.r2.cloudflarestorage.com'


class R2:
    """Single PUT per object. Use credentials restricted to a private staging bucket."""

    def __init__(self, account: str, bucket: str):
        host = endpoint(account, bucket)
        self.bucket = bucket
        # Leave ordinary builds independent of the optional staging SDK.
        config = import_module('botocore.config').Config(
            signature_version='s3v4',
            request_checksum_calculation='when_required', response_checksum_validation='when_required',
            s3={'addressing_style': 'path'})
        self.client = import_module('boto3').client(
            's3', region_name='auto', endpoint_url=f'https://{host}',
            aws_access_key_id=os.environ['R2_STAGING_ACCESS_KEY_ID'],
            aws_secret_access_key=os.environ['R2_STAGING_SECRET_ACCESS_KEY'],
            aws_session_token=os.environ.get('R2_STAGING_SESSION_TOKEN'), config=config)

    def create(self, ref: Object, source: BinaryIO) -> None:
        try:
            self.client.put_object(Bucket=self.bucket, Key=ref.key, Body=source,
                                   ContentLength=ref.size, IfNoneMatch='*')
        except self.client.exceptions.ClientError as error:
            if error.response['ResponseMetadata']['HTTPStatusCode'] != 412:
                raise

    def open(self, ref: Object) -> BinaryIO:
        return self.client.get_object(Bucket=self.bucket, Key=ref.key)['Body']

    def download_url(self, ref: Object) -> str:
        return self.client.generate_presigned_url(
            'get_object', Params={'Bucket': self.bucket, 'Key': ref.key}, ExpiresIn=900)
