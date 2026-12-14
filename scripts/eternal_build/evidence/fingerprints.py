"""Stable build-input digests derived from RPM metadata and archive contents."""

from collections.abc import Callable, Iterable, Sequence
import hashlib
import json
from typing import BinaryIO, TypedDict

from eternal_build.domain.model import Output


# RPM uses the same comparison bits for PROVIDEFLAGS and REQUIREFLAGS.
RPM_LESS, RPM_GREATER, RPM_EQUAL = 2, 4, 8
RPM_COMPARISON = RPM_LESS | RPM_GREATER | RPM_EQUAL

DOCUMENTATION = ('/usr/share/doc/', '/usr/share/man/', '/usr/share/info/', '/usr/share/licenses/')


class FingerprintRecord(Output):
    contract: list[list[str]]
    payload: list[list[str]]


def archive_fingerprint(stream: BinaryIO) -> str:
    """Compare archive contents and order without member timestamps or owners."""
    signature = stream.read(8)
    result = hashlib.sha256(signature)
    if signature != b'!<arch>\n':
        # A linker script or another format named .a keeps its exact digest.
        while chunk := stream.read(1024 * 1024):
            result.update(chunk)
        return result.hexdigest()
    while header := stream.read(60):
        if len(header) != 60 or header[-2:] != b'`\n':
            raise ValueError('invalid static archive member header')
        size = int(header[48:58])
        if size < 0:
            raise ValueError('invalid static archive member size')
        result.update(header[:16] + b' ' * 24 + header[40:])
        remaining = size + size % 2
        while remaining:
            chunk = stream.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise ValueError('truncated static archive member')
            result.update(chunk)
            remaining -= len(chunk)
    return result.hexdigest()


def dependency_contract(query: Callable[[str], Iterable[str]], evr: Sequence[str]) -> list[list[str]]:
    """Ignore local release churn while preserving external version constraints."""
    epoch, version, release = evr
    own = f'{version}-{release}'
    versions = {f'{epoch}:{own}'}
    if epoch == '0':
        versions.add(own)
    contract = []
    for kind in ('PROVIDE', 'REQUIRE'):
        for line in query(f'[%{{{kind}NAME}}\t%{{{kind}FLAGS}}\t%{{{kind}VERSION}}\n]'):
            name, flags, value = line.split('\t')
            # Only sibling pins may require the source's exact EVR. Preserve
            # RPM version floors and independently versioned capabilities.
            if int(flags) & RPM_COMPARISON == RPM_EQUAL and value in versions:
                value = value.removesuffix('-' + release)
            contract.append([kind, name, flags, value])
    return sorted(contract)


def fingerprint(records: Iterable[FingerprintRecord], all_files: bool = False) -> str:
    """Compare usable build inputs, including tools, generators and linker data."""
    inputs = {}
    for record in records:
        # Tool inputs can live anywhere (including /usr/share). Exclude only
        # documentation trees. Explicit policy providers retain every file.
        full = all_files or any(value.startswith('rpmx(') for value in record['provides'])
        files = [item for item in record['payload']
                 if full or not item[0].startswith(DOCUMENTATION)]
        if files or record['contract']:
            inputs[record['name']] = [record['contract'], files]
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
