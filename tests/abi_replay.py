"""Check the ABI fixture's release contract. This never publishes packages."""

import json
import re
from pathlib import Path
import sys

ARCHES = ('x86_64', 'aarch64')
EXPECTED = {
    'g0': {'abi-a': 0, 'abi-unrelated': 0, 'abi-b': 1, 'abi-app': 2},
    'cascade': {'abi-a': 0, 'abi-b': 1, 'abi-app': 2},
    'stable': {'abi-a': 0, 'abi-b': 1},
    'export': {'abi-a': 0},
}


def verify_results(arch, results):
    if set(results) != set(EXPECTED):
        raise ValueError(f'incomplete scenarios on {arch}')
    original = results['g0']['inventory']
    if set(original) != set(EXPECTED['g0']) | {'abi-a-devel'}:
        raise ValueError(f'incomplete baseline on {arch}')
    for name, waves in EXPECTED.items():
        result = results[name]
        inventory = result['inventory']
        if any(not isinstance(value, str) or not re.fullmatch(r'sha256:[a-f0-9]{64}|sha512:[a-f0-9]{128}', value)
               for value in inventory.values()):
            raise ValueError(f'invalid RPM checksum on {arch}/{name}')
        if result['waves'] != waves or result['build_count'] != len(waves):
            raise ValueError(f'unexpected builds on {arch}/{name}')
        if name == 'g0':
            continue
        if result.get('clean_install') != 'passed':
            raise ValueError(f'incomplete clean install on {arch}/{name}')
        if name == 'cascade':
            size = result.get('restored_bytes')
            if type(size) is not int or size <= 0:
                raise ValueError(f'incomplete acceptance restore on {arch}')
        changed = {rpm for rpm in original if original[rpm] != inventory.get(rpm)}
        if inventory.keys() != original.keys() or changed != set(waves) | {'abi-a-devel'}:
            raise ValueError(f'unexpected RPM changes on {arch}/{name}')


def timings(events):
    """Do not substitute local build duration for missing hosted timestamps."""
    stamps = {}
    for event in events:
        if 'time_s' not in event:
            continue
        kind = event['event']
        stream = (event.get('base'), event.get('arch'), event.get('attempt'))
        if kind in stamps:
            raise ValueError(f'duplicate timestamp for {kind}')
        stamps[kind] = stream, event['time_s']
    durations = {}
    for key, start, end in [('worker_wait_s', 'dispatched', 'started'),
                            ('pr_s', 'submitted', 'queued'), ('queue_s', 'queued', 'merged'),
                            ('publication_lag_s', 'merged', 'published')]:
        durations[key] = None
        if start in stamps and end in stamps:
            if stamps[start][0] != stamps[end][0]:
                raise ValueError(f'mixed streams for {key}')
            duration = stamps[end][1] - stamps[start][1]
            if duration < 0:
                raise ValueError(f'invalid {key} timestamps')
            durations[key] = duration
    return durations


def replay(events):
    """Replay an ordered trace. A new base invalidates both native results."""
    events = list(events)
    interventions = sum(event['event'] == 'manual' for event in events)
    if interventions:
        raise ValueError(f'{interventions} manual interventions')
    base = None
    accepted = {}
    lost = set()
    for event in events:
        kind = event['event']
        if kind == 'base':
            if event['base'] != base:
                base = event['base']
                accepted.clear()
                lost.clear()
            continue
        if kind in ('dispatched', 'started', 'submitted', 'queued', 'merged', 'published'):
            continue
        arch = event['arch']
        if arch not in ARCHES or base is None:
            raise ValueError('unknown target or missing baseline')
        attempt = (arch, event['attempt'])
        if event['base'] != base or attempt in lost:
            continue
        if kind == 'lost':
            lost.add(attempt)
        elif kind == 'blocked':
            raise ValueError(f"{arch}: {event['reason']}")
        elif kind == 'complete':
            if accepted.setdefault(arch, event) != event:
                raise ValueError(f'conflicting results for {arch}')
            verify_results(arch, event['results'])
        else:
            raise ValueError(f'unknown event {kind}')
    missing = set(ARCHES) - accepted.keys()
    if missing:
        raise ValueError(f'missing results for {sorted(missing)}')
    return {'targets': accepted, 'timings': timings(events), 'interventions': interventions}


def native_reports(root, revision):
    events = [{'event': 'base', 'base': revision}]
    for arch in ARCHES:
        path = root / f'abi-{arch}/abi-report.json'
        try:
            event = json.loads(path.read_text())
        except FileNotFoundError as error:
            raise ValueError(f'missing native report for {arch} at {revision}') from error
        if event['event'] != 'complete' or event['arch'] != arch or event['base'] != revision:
            raise ValueError(f'unexpected native report for {arch} at {revision}')
        if event.get('expected') != EXPECTED:
            raise ValueError(f'unexpected ABI plan for {arch}')
        events.append(event)
    return replay(events)


if __name__ == '__main__':
    root, revision = sys.argv[1:]
    print(json.dumps(native_reports(Path(root), revision), indent=2, sort_keys=True))
