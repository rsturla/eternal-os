"""Publish signed references to the exact RPMs in one rolling generation."""

from collections import defaultdict
from collections.abc import Mapping
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any
from urllib.parse import urljoin

from eternal_build.evidence.elf import verify_objects
from eternal_build.planner.impact import remember
from eternal_build.domain.model import Candidate, Transaction
from eternal_build.adapters.repository import inspect_rpm, read_remote


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def signature(data: bytes, key: bytes, verify: str | None = None) -> str:
    with tempfile.TemporaryDirectory(prefix='eternal-evidence-') as tmp:
        cmd = ['gpg', '--homedir', tmp, '--batch', '--no-auto-key-retrieve']
        subprocess.run([*cmd, '--import'], input=key, check=True, stdout=subprocess.DEVNULL)
        if verify is None:
            return subprocess.check_output([*cmd, '--pinentry-mode', 'error', '--armor',
                                            '--detach-sign', '--output', '-'], input=data).decode()
        path = Path(tmp) / 'manifest.asc'
        path.write_text(verify)
        subprocess.run([*cmd, '--verify', path, '-'], input=data, check=True)
        return verify


def publish(root: Path, arches: list[str], manifest: dict, key: Path) -> None:
    """Inspect the release after signing. Never sign metadata supplied by a PR worker."""
    directory = root / 'evidence'
    directory.mkdir()
    refs = {}
    for arch in arches:
        records = [inspect_rpm(path) for path in sorted(root.glob(f'*/{arch}/*.rpm'))]
        if not records:
            raise ValueError(f'empty release inventory for {arch}')
        objects = {}
        for rpm in records:
            if 'objects' not in rpm:
                raise ValueError(f'incomplete ELF inventory for {rpm["name"]}/{arch}')
            for path, obj in rpm['objects'].items():
                objects[f'{rpm["name"]}:{path}'] = obj
        verify_objects(arch, objects)
        data = gzip.compress(canonical({'schema': 1, 'arch': arch, 'rpms': records}), mtime=0)
        name = hashlib.sha256(data).hexdigest()
        (directory / name).write_bytes(data)
        refs[arch] = name
    manifest['evidence'] = refs
    manifest['signature'] = signature(canonical(manifest), Path(key).read_bytes())
    # Keep a signed generation addressable after the rolling pointer advances.
    document = canonical(manifest)
    (directory / hashlib.sha256(document).hexdigest()).write_bytes(document)


def authenticate(base: str, manifest: Mapping[str, Any]) -> None:
    if 'signature' not in manifest and 'evidence' not in manifest:
        if os.environ.get('ETERNAL_METADATA_KEY'):
            raise ValueError('a signed generation is required')
        return
    body = dict(manifest)
    signed = body.pop('signature', None)
    if not isinstance(signed, str) or not isinstance(body.get('evidence'), dict):
        raise ValueError('invalid signed generation')
    pinned = os.environ.get('ETERNAL_METADATA_KEY')
    if pinned:
        key = Path(pinned).read_bytes()
    elif base.startswith(('https://', 'file://')):
        key = read_remote(urljoin(base.rstrip('/') + '/', '../RPM-GPG-KEY-eternal'), lambda r: r.read())
    else:
        raise ValueError('published evidence requires a trusted origin or pinned key')
    signature(canonical(body), key, signed)


def read_index(base: str, arch: str, ref: str, inventory: list[Any]) -> list[Candidate]:
    if not re.fullmatch('[0-9a-f]{64}', ref):
        raise ValueError('invalid evidence reference')
    data = read_remote(base.rstrip('/') + '/evidence/' + ref, lambda r: r.read())
    if hashlib.sha256(data).hexdigest() != ref:
        raise ValueError(f'published evidence checksum mismatch for {arch}')
    index = json.loads(gzip.decompress(data))
    if index['schema'] != 1 or index['arch'] != arch:
        raise ValueError(f'incompatible evidence for {arch}')
    records = index['rpms']
    # Repository generators may choose either digest. Match the complete
    # inventory, including retained binaries and same-EVR replacements.
    remaining = {(r['name'], r['source'], tuple(r['evr']), r['checksum']) for r in inventory}
    if len(remaining) != len(records) or len(records) != len(inventory):
        raise ValueError(f'evidence inventory differs for {arch}')
    for rpm in records:
        if rpm['arch'] not in (arch, 'noarch'):
            raise ValueError(f'foreign evidence RPM for {arch}')
        for algorithm in ('sha256', 'sha512'):
            identity = (rpm['name'], rpm['source'], tuple(rpm['evr']), algorithm + ':' + rpm[algorithm])
            if identity in remaining:
                remaining.remove(identity)
                break
        else:
            raise ValueError(f'evidence RPM mismatch for {rpm["name"]}/{arch}')
    return records


def bind_dependencies(records: list[Candidate], inventory: list[Any]) -> None:
    # Repo generators can filter internal requirements. Use signed RPM headers
    # as the planner's authority, even for retained or external source families.
    signed = {algorithm + ':' + rpm[algorithm]: rpm for rpm in records for algorithm in ('sha256', 'sha512')}
    for entry in inventory:
        rpm = signed[entry['checksum']]
        entry.update(provides=rpm['provides'], requires=rpm['requires'])


def restore(state: Transaction, base: str) -> None:
    refs = state['published'].get('evidence')
    if refs is None:
        return
    for arch in state['arches']:
        families: dict[str, list[Candidate]] = defaultdict(list)
        records = read_index(base, arch, refs[arch], state['baseline'][arch])
        bind_dependencies(records, state['baseline'][arch])
        for rpm in records:
            families[rpm['source']].append(rpm)
        for name, recipe in state['catalog'].items():
            records = [rpm for source in recipe['targets'][arch]['sources'] for rpm in families[source]]
            if records:
                state['baseline_interfaces'].setdefault(name, {})[arch] = remember(state, name, records)
