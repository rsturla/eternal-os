"""Allow verified dependency rebuilds only when refreshing a settled checkpoint."""

import copy
from functools import cache
from pathlib import Path
import tempfile
from urllib.error import HTTPError, URLError

from eternal_build.adapters import repository, rpmx
from eternal_build.domain.model import Surface, Transaction
from eternal_build.planner.graph import consumer_evidence, locked_inputs
from eternal_build.planner.impact import affected_inputs, digest, shared_library, surfaces


class StaleCheckpoint(ValueError):
    """A new build can resolve this difference. Corrupt evidence must stop the run."""


def dependency_interfaces(state: Transaction):
    """Inspect only changed RPMs. Share the result across roots and consumers."""
    @cache
    def interface(arch: str, name: str, source: str, checksum: str) -> Surface:
        matches = [entry for entry in state['baseline'][arch]
                   if entry['name'] == name and entry['source'] == source]
        if len(matches) != 1:
            raise StaleCheckpoint(f'no unique baseline RPM for {name}/{arch}')
        with tempfile.TemporaryDirectory(prefix='eternal-input-') as directory:
            try:
                path = repository.baseline_rpm(matches[0], Path(directory))
            except HTTPError as error:
                if error.code not in (404, 410):
                    raise
                raise StaleCheckpoint(f'missing baseline RPM for {name}/{arch}') from error
            except URLError as error:
                if not isinstance(error.reason, FileNotFoundError):
                    raise
                raise StaleCheckpoint(f'missing snapshot RPM for {name}/{arch}') from error
            rpm = repository.inspect_rpm(path)
        if (rpm['name'] != name or rpm['source'] != source or rpm['arch'] not in (arch, 'noarch')
                or checksum != 'sha512:' + rpm['sha512']):
            raise ValueError(f'input lock does not identify baseline RPM for {name}/{arch}')
        surface = surfaces([rpm])[name]
        # Go builds compile the installed standard library from source.
        # A release-only rebuild can keep it, but a source change cannot.
        if any(row[0].endswith('.go') for row in rpm['payload']):
            # Include cgo, assembly and embedded data in the source tree.
            sources = [row for row in rpm['payload'] if '/src/' in row[0] or
                       row[0].endswith(('.go', '.syso', '.s', '.S', '.c', '.cc', '.cpp', '.cxx', '.C'))]
            surface['incorporated'] = digest([surface['incorporated'], sources, rpm['evr'][:2]])
        return surface

    return interface


def roots(record):
    inputs = record['inputs']
    return {'root': inputs['root'], 'sysroot': inputs.get('sysroot'),
            **{'test:' + key: value for key, value in (inputs.get('tests') or {}).items()}}


def changed_packages(planned, comparison):
    previous = roots(planned)
    for role, root in roots(comparison).items():
        if not root or not previous.get(role):
            continue
        packages = previous[role]['packages']
        for target, entries in root['packages'].items():
            prior = packages.get(target, [])
            by_name = {item['name']: item for item in entries}
            if (len(by_name) != len(entries) or len(prior) != len(entries)
                    or by_name.keys() != {item['name'] for item in prior}):
                raise StaleCheckpoint(f'RPM selection changed for {role}/{target}')
            entries[:] = [by_name[item['name']] for item in prior]
            for left, right in zip(prior, entries, strict=True):
                if left != right:
                    yield left, right


def verify_refresh(old, current, name, arch, planned, resolved, before, after):
    """Keep worker verification exact. Substitute only proven equivalent RPM identities."""
    try:
        rpmx.verify_resolution(planned, resolved, arch)
        return
    except ValueError as error:
        locked = locked_inputs(old, name, arch)
        if not locked or not planned.get('payloads') or not resolved.get('payloads'):
            raise StaleCheckpoint(str(error)) from error

    comparison = copy.deepcopy(resolved)
    replacements = {}
    evidence = {}
    consumers, constraints = consumer_evidence(old, name, arch)
    for left, right in changed_packages(planned, comparison):
        if (left['name'] != right['name'] or left['origin'] != right['origin']
                or right['origin'].get('repository') != 'eternal'):
            continue
        binary = right['name']
        owners = [provider for provider, names in locked.items() if binary in names]
        if len(owners) != 1 or owners[0] in old['builds'][name]['view']:
            continue
        provider = owners[0]
        policy = current['policy'].get(provider, [])
        if name in policy or '*' in policy or provider not in current['catalog']:
            continue
        source = repository.source_name(right.get('srpm'))
        if (repository.source_name(left.get('srpm')) != source
                or source not in current['catalog'][provider]['targets'][arch]['sources']):
            continue
        original, fresh = left['checksum'], right['checksum']
        if original == fresh or original not in planned['payloads'] or fresh not in resolved['payloads']:
            continue
        # The original lock survives multiple baseline changes. Its RPM
        # may no longer appear in the immediately preceding repository.
        prior = old.get('surfaces', {}).get(original, {}).get(binary)
        if prior is None:
            prior = before(arch, binary, source, original)
        updated = after(arch, binary, source, fresh)
        if prior['arch'] != updated['arch']:
            raise StaleCheckpoint(f'RPM architecture changed for {binary}/{arch}')
        missing = prior.get('objects', {}).keys() - updated.get('objects', {}).keys()
        if any(shared_library(path) for path in missing):
            raise StaleCheckpoint(f'missing ELF evidence for {binary}/{arch}')
        changes = affected_inputs({binary: prior}, {binary: updated}, {binary}, set(), consumers, constraints)
        if changes:
            raise StaleCheckpoint(f'build interface changed for {binary}/{arch}: {sorted(changes)}')
        evidence[original] = {binary: prior}
        replacements[fresh] = original
        for field in ('evr', 'srpm', 'size', 'checksum'):
            right[field] = left[field]
    comparison['payloads'] = sorted(replacements.get(item, item) for item in resolved['payloads'])
    try:
        rpmx.verify_resolution(planned, comparison, arch)
    except ValueError as error:
        raise StaleCheckpoint(str(error)) from error
    current['surfaces'].update(evidence)
