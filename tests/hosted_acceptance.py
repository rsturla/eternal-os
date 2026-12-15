"""Bridge three isolated staging jobs using an ABI fixture and a one-use grant."""

import hashlib
import json
import os
from pathlib import Path
import platform
import sys
import time
from urllib.request import Request, urlopen
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

from eternal_build.adapters import objects
from eternal_build.adapters.signed_reads import SignedReads
from eternal_build.domain import identity
from eternal_build.services import acceptance_inputs
from eternal_build.evidence.acceptance import replay_digest

URL = 'https://eternal-build-staging.robertsturla.workers.dev/staging/acceptance/'
PACKAGE = 'abi-app'


def output(**fields):
    with Path(os.environ['GITHUB_OUTPUT']).open('a') as stream:
        for key, value in fields.items():
            print(f'{key}={value}', file=stream)


def prepare(directory):
    arch = platform.machine()
    work = directory / 'abi/.work/cascade'
    store = objects.Local(directory / 'objects')
    root = acceptance_inputs.stage(store, work / 'transaction/state.json', work / 'artifacts',
                                   work / 'rolling', arch)
    receipt = work / f'artifacts/accepted-abi-app-{arch}/abi-app/{arch}/source-manifest.json'
    output(index=root.sha256, size=root.size, receipt=replay_digest(json.loads(receipt.read_bytes())))


def exchange(role, assignment, payload=None):
    audience = f'urn:eternal:staging:acceptance:{role}:{assignment}'
    request = Request(os.environ['ACTIONS_ID_TOKEN_REQUEST_URL'] + '&audience=' + audience,
                      headers={'Authorization': 'Bearer ' + os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']})
    with urlopen(request, timeout=20) as response:
        jwt = json.load(response)['value']
    headers = {'Authorization': 'Bearer ' + jwt, 'X-Assignment': assignment,
               'User-Agent': 'Eternal-OS/1.0', 'Content-Type': 'application/json'}
    request = Request(URL + role, method='POST', headers=headers,
                      data=json.dumps(payload).encode() if payload else None)
    with urlopen(request, timeout=20) as response:
        return response.read()


def offer(directory, root, arch):
    # The signer handles only content-addressed files. Never import or execute a build artifact.
    store = objects.Local(directory / 'objects')
    remote = objects.R2(os.environ['CLOUDFLARE_ACCOUNT_ID'], os.environ['R2_STAGING_BUCKET'])
    refs = acceptance_inputs.batch_objects(store, root, arch, [PACKAGE])
    for ref in acceptance_inputs.inventory(store, root) - {root}:
        objects.put(remote, store.root / ref.key, ref.sha256)
    objects.put(remote, store.root / root.key, root.sha256)
    now = int(time.time())
    revision = hashlib.sha256(f"fixture:{os.environ['GITHUB_SHA']}:{os.environ['GITHUB_RUN_ID']}".encode()).hexdigest()
    record = identity.assign(revision, root.sha256, now + 900, now=now)
    assignment = identity.digest(record)
    exchange('offer', assignment, {'assignment': identity.canonical(record).decode(),
                                    'urls': {ref.key: remote.download_url(ref) for ref in refs}})
    output(assignment=assignment, account=os.environ['CLOUDFLARE_ACCOUNT_ID'], bucket=remote.bucket)
    print(f'Granted {len(refs)} objects, {sum(ref.size for ref in refs)} bytes')


def restore(directory, root, arch):
    assignment = os.environ['ASSIGNMENT']
    urls = json.loads(exchange('claim', assignment))
    try:
        exchange('claim', assignment)
    except HTTPError as error:
        if error.code != 409:
            raise
    else:
        raise RuntimeError('coordinator allowed a second claim')
    store = SignedReads(os.environ['CLOUDFLARE_ACCOUNT_ID'], os.environ['R2_STAGING_BUCKET'], urls)
    size = acceptance_inputs.materialize(store, root, arch, [PACKAGE], directory / 'batch')
    from test_build_waves_integration import BuildWavesIntegration, FIXTURE, wave_fixture
    BuildWavesIntegration.root = directory
    BuildWavesIntegration.arch = arch
    mirror, = Path('/tmp/abi-tools', arch, 'mirror').iterdir()
    BuildWavesIntegration.tools = mirror
    project = BuildWavesIntegration.project('fixture', chain=False)
    wave_fixture.abi_recipes(project, FIXTURE)
    print(f'Restored {size} bytes on {arch}, duplicate claim rejected')


if __name__ == '__main__':
    action, directory = sys.argv[1:]
    if action == 'compare':
        if replay_digest(json.loads(Path(directory).read_bytes())) != os.environ['RECEIPT']:
            raise SystemExit('restored inputs did not reproduce the original acceptance')
    elif action == 'prepare':
        prepare(Path(directory))
    else:
        index = objects.Object(os.environ['INDEX'], int(os.environ['SIZE']))
        if action == 'offer':
            offer(Path(directory), index, os.environ['TARGET_ARCH'])
        elif action == 'restore':
            restore(Path(directory), index, platform.machine())
        else:
            raise SystemExit('unknown operation')
