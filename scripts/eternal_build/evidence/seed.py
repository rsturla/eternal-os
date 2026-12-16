"""One-time admission of a RHEL-built tool through normal rolling acceptance."""

import hashlib
import json
from pathlib import Path
import re
import subprocess


def pins(recipe: Path) -> dict[str, str]:
    path = recipe.with_name('rhel-inputs.json')
    if not path.exists():
        return {}
    return parse_pins(path.read_bytes())


def parse_pins(data: bytes) -> dict[str, str]:
    values = json.loads(data)
    if (not isinstance(values, dict) or set(values) != {'x86_64', 'aarch64'}
            or not all(isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) for value in values.values())):
        raise ValueError('invalid RHEL input pins')
    return values


def check_inputs(expected: str, checksums: list[str]) -> None:
    if not checksums or not all(re.fullmatch('sha512:[0-9a-f]{128}', item) for item in checksums):
        raise ValueError('incomplete RHEL build inputs')
    actual = hashlib.sha256('\n'.join(sorted(checksums)).encode()).hexdigest()
    if actual != expected:
        raise ValueError(f'RHEL build inputs changed: {actual}')


def require_absent(name, baseline):
    for arch, entries in baseline.items():
        if any(name in (entry['name'], entry['source']) for entry in entries):
            raise ValueError(f'{name} already exists on {arch}; use the native recipe')


def release_pins(root, tree, builds):
    """Trust the release tree for authorization, not a worker's description of it."""
    paths = subprocess.check_output(['git', '-C', root, 'ls-tree', '-r', '--name-only', tree, '--', 'packages'],
                                    text=True).splitlines()
    return {name: parse_pins(subprocess.check_output(['git', '-C', root, 'show', f'{tree}:{path}']))
            for name in builds if (path := f'packages/{name}/rhel-inputs.json') in paths}


def verify_release(state, packages, signing_key, approved):
    """Check the accepted RPM itself before signing. No bootstrap-only publication path."""
    from eternal_build.evidence import provenance

    seeds = {}
    for name, build in state['builds'].items():
        pins_by_arch = state['catalog'][name].get('rhel_seed')
        if pins_by_arch != approved.get(name):
            raise ValueError(f'RHEL seed declaration differs from release tree for {name}')
        if not pins_by_arch:
            continue
        if not signing_key:
            raise ValueError('RHEL seed publication requires a signing key')
        require_absent(name, state['baseline'])
        bundle = packages / name
        for arch in state['arches']:
            target = build['targets'][arch]
            if len(target['rpms']) != 1 or target['consumed']:
                raise ValueError('expected one standalone RHEL seed RPM')
            rpm = target['rpms'][0]
            record = json.loads((bundle / arch / 'source-manifest.json').read_text())
            if (rpm['name'] != name or rpm['source'] != name or record['acceptance'] != 'passed'
                    or name not in record.get('installed', [])):
                raise ValueError(f'missing installed seed acceptance for {name}/{arch}')
            receipt = provenance.read(bundle / arch / rpm['file'])
            if (not receipt or receipt.get('roots_complete') is not True
                    or receipt.get('arch') != arch or receipt.get('output') != name):
                raise ValueError(f'invalid seed receipt for {name}/{arch}')
            check_inputs(pins_by_arch[arch], [item['checksum'] for item in receipt['inputs']])
        seeds[name] = pins_by_arch
    return seeds
