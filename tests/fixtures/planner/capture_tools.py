"""Reduce the #99 locks and #99 → #100 RPM changes to an offline selection case."""

from collections import defaultdict
import json
from pathlib import Path
import runpy
import sys
import tempfile
from zipfile import ZipFile

import yaml

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'scripts'))
from planner.impact import compare_tools, surfaces
from planner.repository import inspect_rpm

PROVIDERS = ['binutils', 'libffi', 'perl-5.44', 'python-3.15']
input_history = runpy.run_path(str(ROOT / 'scripts/package-artifacts.py'))['input_history']


def locks(archive, state):
    groups = defaultdict(list)
    for consumer, build in state['builds'].items():
        targets = []
        for arch, target in build['targets'].items():
            path = f"readiness/wave-{build['wave']}/{consumer}/{arch}/inputs/{arch}.json"
            data = json.loads(archive.read(path))
            paths = {checksum.replace(':', '/', 1) for checksum in data['payloads']}
            # Candidate bytes are unavailable here. Match the recorded SRPM ownership.
            evidence = input_history(Path('.'), paths, data['inputs'], dict(catalog=state['catalog'], builds={}), arch)
            assert evidence['consumed'] == target['consumed']
            targets.append(tuple(sorted(name for p in PROVIDERS for name in evidence['locked'].get(p, []))))
        assert len(targets) == 2 and targets[0] == targets[1]
        groups[targets[0]].append(consumer)
    return [{'installed': list(names), 'consumers': sorted(group)} for names, group in sorted(groups.items())]


def inspect(directory, number, state, provider, arch):
    build = state['builds'][provider]
    filename = f"{number}-binary-w{build['wave']}-{provider}-{arch}.zip"
    result = {}
    with ZipFile(directory / filename) as archive, tempfile.TemporaryDirectory() as tmp:
        for rpm in build['targets'][arch]['rpms']:
            path = Path(archive.extract(f"{provider}/{arch}/{rpm['file']}", tmp))
            record = inspect_rpm(path)
            assert record['name'] == rpm['name'] and record['sha256'] == rpm['sha256']
            result[record['name']] = record
    return result


def capture(directory):
    with ZipFile(directory / '99-w24.zip') as archive:
        old = json.loads(archive.read('state.json'))
        groups = locks(archive, old)
    with ZipFile(directory / '100-w15.zip') as archive:
        new = json.loads(archive.read('state.json'))
    changes, rules = {}, []
    for arch in old['arches']:
        changes[arch] = {}
        for provider in PROVIDERS:
            a = inspect(directory, 99, old, provider, arch)
            b = inspect(directory, 100, new, provider, arch)
            assert a.keys() == b.keys()
            before, after = surfaces(a.values()), surfaces(b.values())
            changes[arch][provider] = {}
            for name in sorted(a):
                x, y = before[name], after[name]
                changed = {key: [x[key], y[key]] for key in x if x[key] != y[key] and key != 'full'}
                assert changed.keys() <= {'incorporated', 'tools'}
                changes[arch][provider][name] = changed
                if name == provider and 'tools' in changed:
                    rule, _ = compare_tools(a[name], b[name], 'Replay only')
                    rules.append(rule)
    return dict(groups=groups, changes=changes, rules=rules)


if __name__ == '__main__':
    print(yaml.safe_dump(capture(Path(sys.argv[1])), sort_keys=False), end='')
