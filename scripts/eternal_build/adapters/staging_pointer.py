"""Conditional replacement of a single private R2 staging pointer."""

from contextlib import closing
import re

from eternal_build.adapters.objects import R2


class R2Pointer:
    def __init__(self, store: R2, fixture: str):
        if not re.fullmatch('[0-9a-f]{32}', fixture):
            raise ValueError('expected a unique staging fixture ID')
        self.store = store
        self.key = 'shadow/v1/fixtures/' + fixture + '/current.json'

    def read(self) -> tuple[str, bytes] | None:
        client = self.store.client
        try:
            result = client.get_object(Bucket=self.store.bucket, Key=self.key)
        except client.exceptions.NoSuchKey:
            return None
        with closing(result['Body']) as body:
            return result['ETag'], body.read()

    def replace(self, previous: str | None, body: bytes) -> bool:
        client = self.store.client
        condition = {'IfNoneMatch': '*'} if previous is None else {'IfMatch': previous}
        try:
            client.put_object(Bucket=self.store.bucket, Key=self.key, Body=body, **condition)
        except client.exceptions.ClientError as error:
            if error.response['ResponseMetadata']['HTTPStatusCode'] == 412:
                return False
            raise
        return True
