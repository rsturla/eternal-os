"""Read a batch over HTTPS without SDK credentials or redirects."""

from http.client import HTTPSConnection
from typing import BinaryIO, cast
from urllib.parse import urlsplit

from eternal_build.adapters.objects import Object, endpoint


class SignedReads:
    def __init__(self, account: str, bucket: str, urls: dict[str, str]):
        self.host = endpoint(account, bucket)
        self.bucket = bucket
        self.urls = urls

    def open(self, ref: Object) -> BinaryIO:
        if ref.key not in self.urls:
            raise PermissionError(f'unassigned object {ref.key}')
        url = urlsplit(self.urls[ref.key])
        path = f'/{self.bucket}/{ref.key}'
        if (url.scheme != 'https' or url.netloc != self.host or url.path != path
                or not url.query or url.fragment):
            raise ValueError('unexpected R2 download URL')
        # Never echo a bearer URL, even on a failed request.
        connection = HTTPSConnection(self.host, timeout=60)
        try:
            connection.request('GET', path + '?' + url.query, headers={'Connection': 'close'})
            response = connection.getresponse()
        except (OSError, ValueError) as error:
            connection.close()
            raise OSError(f'download failed for {ref.key} ({type(error).__name__})') from None
        if response.status != 200:
            response.close()
            connection.close()
            raise OSError(f'download failed for {ref.key} (HTTP {response.status})')
        return cast(BinaryIO, response)
