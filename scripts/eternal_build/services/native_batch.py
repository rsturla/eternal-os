"""Run a trusted slice of one wave. Publish each complete output independently."""

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import platform
import re
import tempfile
import time

from eternal_build.adapters.events import event, operation
from eternal_build.adapters.storage import read_json, unique_fields, write
from eternal_build.domain import identity
from eternal_build.domain.requests import NativeBatch, NativeRequest, Rebuild
from eternal_build.planner.handoff import encode
from eternal_build.services import artifacts, native_inputs


@dataclass(frozen=True)
class Batch:
    assignment: Mapping[str, str]
    expected: str
    checkpoint: str
    arch: str
    sources: Mapping[str, str]

    def check_lease(self) -> None:
        identity.verify_assignment(self.assignment, self.expected, now=int(time.time()))


def read_batch(args: NativeRequest) -> Batch:
    raw = args.batch.read_bytes()
    if hashlib.sha256(raw).hexdigest() != args.expected:
        raise ValueError('unexpected native batch digest')
    data = json.loads(raw, object_pairs_hook=unique_fields)
    if (not isinstance(data, dict) or set(data) != {'schema', 'assignment', 'arch', 'items'}
            or data['schema'] != 'native-batch/v1' or data['arch'] != platform.machine()
            or data['arch'] not in ('aarch64', 'x86_64')
            or not isinstance(data['items'], list) or not data['items']):
        raise ValueError('invalid native batch')
    assignment = identity.read(args.assignment.read_bytes())
    identity.verify_assignment(assignment, data['assignment'], now=int(time.time()))
    plan = encode(args.state, assignment['revision'])
    if hashlib.sha256(plan).hexdigest() != assignment['work']:
        raise ValueError('assignment does not match planner checkpoint')
    wave = json.loads(plan)
    if wave['decision']['action'] != 'build' or data['arch'] not in wave['arches']:
        raise ValueError('not a native build wave')
    sources: dict[str, str] = {}
    for item in data['items']:
        if (not isinstance(item, dict) or set(item) != {'name', 'source'}
                or not isinstance(item['name'], str) or not re.fullmatch('[a-zA-Z0-9_][a-zA-Z0-9_+.-]*', item['name'])
                or item['name'] in sources or item['name'] not in wave['decision']['packages']
                or not isinstance(item['source'], str) or not re.fullmatch('[a-f0-9]{64}', item['source'])):
            raise ValueError('invalid or repeated native target')
        sources[item['name']] = item['source']
    return Batch(assignment, data['assignment'], wave['checkpoint'], data['arch'], sources)


def checked_source(batch: Batch, name: str, bundle: Path, state: dict) -> dict:
    if name not in batch.sources:
        raise ValueError('unassigned source')
    manifest = bundle / 'manifest.json'
    artifacts.verify_file(manifest, batch.sources[name])
    data = read_json(manifest)
    if (data.get('package') != name or data.get('repository_id') != batch.checkpoint
            or data.get('build_release') != str(state['build_release'] + state['wave'])
            or data.get('recipe_hash') != state['catalog'][name]['hash']
            or data.get('view') != state['interfaces'] or batch.arch not in data.get('targets', {})):
        raise ValueError(f'wrong source or checkpoint for {name}')
    return data


def run(args: NativeBatch) -> None:
    batch = read_batch(args)
    arch = batch.arch
    state = read_json(args.state)
    args.output.mkdir(parents=True, exist_ok=False)
    for name, source in batch.sources.items():
        batch.check_lease()
        directory = args.inputs / name
        bundle = directory / 'bundle'
        data = checked_source(batch, name, bundle, state)
        archive = None if args.payload_store else directory / 'inputs'
        if args.payload_store:
            keys = native_inputs.locked(bundle / 'inputs' / f'{arch}.json', data['targets'][arch]['inputs'])
            with operation('native.restore', package=name, arch=arch):
                size = native_inputs.unpack(args.payload_store, args.cache, keys)
                event('native.inputs', package=name, arch=arch, objects=len(keys), bytes=size)
            batch.check_lease()
        with (tempfile.TemporaryDirectory(dir=args.output.parent) as tmp,
              operation('native.rebuild', package=name, arch=arch)):
            stage = Path(tmp)
            artifacts.rebuild(Rebuild(arch=arch, bundle=bundle, transaction=args.state, inputs=archive,
                                      cache=args.cache, output=stage, rpmx=args.rpmx))
            result = stage / name / arch
            write(result / 'target.json', {'schema': 'native-result/v1', 'batch': args.expected,
                                           'name': name, 'arch': arch, 'source': source,
                                           'manifest': artifacts.digest(result / 'source-manifest.json')})
            batch.check_lease()
            (stage / name).rename(args.output / name)
