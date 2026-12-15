"""Exercise the signed eternal-base install in a new offline root."""

import json
import os
from pathlib import Path
import platform
import re
import subprocess

from eternal_build.adapters import repodata, repository, storage
from eternal_build.evidence import generation

ROOT = Path(__file__).resolve().parents[3]


def check_inventory(transaction: dict, installed: list[str], arch: str) -> None:
    selected = []
    requested = []
    for rpm in transaction['rpms']:
        name = rpm['nevra']
        if (rpm['action'] != 'Install' or rpm['repo_id'] != '@stored_transaction(eternal)'
                or not name.endswith(('.' + arch, '.noarch'))):
            raise ValueError(f'unexpected package transaction for {name}')
        selected.append(name)
        if rpm['reason'] == 'User':
            requested.append(name)
        elif rpm['reason'] != 'Dependency':
            raise ValueError(f'unexpected package reason for {name}')
    if len(requested) != 1 or not requested[0].startswith('eternal-base-rolling-'):
        raise ValueError('expected only eternal-base as the image request')
    if (len(set(selected)) != len(selected) or sorted(selected) != sorted(installed)):
        raise ValueError(f'installed inventory differs from the solver transaction: {set(selected) ^ set(installed)}')


def startup(arch: str) -> list[str]:
    """Use rpmx's expanded command. Never execute a recipe on the host."""
    recipe = ROOT / 'packages/eternal-base/package.yaml'
    plan = subprocess.check_output([os.environ.get('RPMX', 'rpmx'), 'plan', str(recipe),
                                    '--arch', arch, '--json'], cwd=ROOT)
    matched = [test for cell in json.loads(plan)['plan']['cells'] for test in cell['tests']
               if test.get('output') == 'eternal-base' and test['name'] == 'startup']
    if (len(matched) != 1 or matched[0]['mode'] != 'installed' or matched[0]['network']
            or matched[0]['optional'] or matched[0]['skip'] or not matched[0]['argv']):
        raise ValueError('expected one required offline eternal-base startup command')
    return matched[0]['argv']


def check(args) -> None:
    import yaml

    arch = platform.machine()
    profile = yaml.safe_load((ROOT / 'profiles/eternal.profile.yaml').read_text())
    if arch not in profile['archs']:
        raise ValueError(f'unsupported native architecture {arch}')
    image = profile['builder']['image']
    repo = args.repository.resolve()
    index = repo / 'repodata/repomd.xml'
    if repository.digest(index) != args.index_sha256:
        raise ValueError('repository index differs from the pinned generation')
    key = args.public_key.resolve()
    generation.signature(index.read_bytes(), key.read_bytes(), index.with_suffix('.xml.asc').read_text())
    repodata.verify(index)
    output = args.output
    output.mkdir(parents=True)
    script = Path(__file__).with_name('check_base.sh')
    probe = startup(arch)
    command = ['podman', 'run', '-i', '--rm', '--network=none',
               '-v', f'{repo}:/candidate:ro,z', '-v', f'{key}:/key:ro,z',
               image, 'bash', '-s', '--', args.index_sha256, *probe]
    log = output / 'install.log'
    with log.open('wb') as diagnostics:
        result = subprocess.run(command, input=script.read_bytes(), stdout=subprocess.PIPE, stderr=diagnostics)
    if result.returncode or re.search(rb'scriptlet.*(fail|error)|error.*scriptlet', log.read_bytes(), re.I):
        raise ValueError(f'fresh base install or startup failed, see {log}')
    raw, inventory = result.stdout.decode().split('\n---inventory---\n')
    transaction = json.loads(raw, object_pairs_hook=storage.unique_fields)
    installed = inventory.splitlines()
    check_inventory(transaction, installed, arch)
    storage.write(output / 'base.json', {
        'schema': 'base-install/v1', 'arch': arch, 'index': args.index_sha256,
        'builder': image, 'key': repository.digest(key), 'requested': ['eternal-base'],
        'transaction': transaction, 'installed': installed, 'log': repository.digest(log),
        'runner': repository.digest(script), 'probe': probe,
    })
