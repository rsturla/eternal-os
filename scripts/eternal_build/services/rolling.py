"""Compose rolling metadata over immutable objects already present in the bucket."""

import json
import re
from pathlib import Path
import shutil
import tempfile

from eternal_build.adapters import filtering, repodata, repository
from eternal_build.evidence import generation
from eternal_build.planner.graph import ARCHES


def inventory(directory: Path) -> dict:
    """Every NEVRA must resolve to exactly one checksum and relative object."""
    repodata.verify(directory / 'repodata/repomd.xml')
    records = {}
    for package in repository.primary(directory):
        version = package.find('{*}version')
        checksum = package.find('{*}checksum')
        location = package.find('{*}location')
        if version is None or checksum is None or location is None or set(location.attrib) != {'href'}:
            raise ValueError(f'incomplete or non-local package in {directory}')
        identity = (package.findtext('{*}name'), package.findtext('{*}arch'),
                    version.get('epoch', '0'), version.get('ver'), version.get('rel'))
        if (not all(identity) or not location.attrib['href']
                or not re.fullmatch(r'sha256:[0-9a-f]{64}|sha512:[0-9a-f]{128}',
                                    f"{checksum.get('type')}:{checksum.text}")):
            raise ValueError(f'invalid package identity or checksum in {directory}')
        if identity in records:
            raise ValueError(f'duplicate package identity: {identity}')
        records[identity] = (checksum.get('type'), checksum.text, location.attrib['href'])
    return records


def compose(previous: Path, delta: Path, archive: Path, replaced: set[str], key: Path | None) -> None:
    """Replace whole source families, preserving exact locations of retained RPMs."""
    with tempfile.TemporaryDirectory(dir=delta.parent) as temp:
        retained = Path(temp) / 'retained'
        merged = Path(temp) / 'merged'
        original = previous / 'repodata/repomd.xml'
        if key:
            generation.signature(original.read_bytes(), key.read_bytes(), original.with_suffix('.xml.asc').read_text())
        repodata.verify(original)
        filtering.filter_repository(previous, retained, replaced)
        old = inventory(retained)
        new = inventory(delta)
        if old.keys() & new.keys():
            raise ValueError('candidate collides with a retained package')
        expected = old | new
        objects = {value[2]: value[:2] for value in expected.values()}
        if len(objects) != len(expected):
            raise ValueError('multiple packages use the same rolling object')
        # Earlier full releases sometimes renamed rolling objects to their
        # digest. The archive keeps the original path for the same bytes.
        historical = inventory(archive)
        for identity, record in expected.items():
            if historical.get(identity, ())[:2] != record[:2]:
                raise ValueError(f'archive missing or conflicting package: {identity}')
        repository.run('mergerepo_c', '--all', '--omit-baseurl', '--no-database', '--nogroups',
                       '--noupdateinfo', '--compress-type=gz', '--outputdir', merged,
                       '--repo', retained.resolve(), '--repo', delta.resolve())
        if inventory(merged) != expected:
            raise ValueError('merged rolling repository differs from expected inventory')
        index = merged / 'repodata/repomd.xml'
        if key:
            index.with_suffix('.xml.asc').write_text(generation.signature(index.read_bytes(), key.read_bytes()))
        shutil.rmtree(delta / 'repodata')
        (merged / 'repodata').rename(delta / 'repodata')


def assemble(packages: Path, rolling: Path, archive: Path, key: Path | None) -> None:
    snapshots = packages / '.rolling'
    replaced = filtering.replacements(packages)
    if not replaced or {p.name for p in snapshots.iterdir()} != {*ARCHES, 'SRPMS'}:
        raise ValueError('incomplete rolling snapshot')
    for previous in snapshots.iterdir():
        compose(previous, rolling / previous.name, archive / previous.name, replaced, key)
    if key:
        # Reconcile the signed evidence with the actual merged indexes before upload.
        manifest = json.loads((rolling / 'build-state.json').read_bytes())
        for arch in ARCHES:
            generation.read_index(rolling.resolve().as_uri(), arch, manifest['evidence'][arch],
                                  repository.baseline_packages(rolling / arch))
