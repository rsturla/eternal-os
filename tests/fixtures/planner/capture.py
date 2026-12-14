"""Reduce downloaded transaction artifacts to the inputs used by the replay tests."""

import json
from pathlib import Path
import sys
from zipfile import ZipFile

import yaml


def state(directory, name):
    with ZipFile(directory / f'{name}.zip') as archive:
        snapshot = json.loads(archive.read('state.json'))
        for package in snapshot['pending']:
            for arch in snapshot['arches']:
                path = f'readiness/wave-{snapshot["wave"]}/{package}/{arch}/run-report.json'
                assert json.loads(archive.read(path))['outcome'] == 'passed'
    return snapshot


def capture(directory):
    old = state(directory, '95')
    new = state(directory, '96')
    repair = state(directory, '95-w11')
    final = state(directory, '95-final')
    arches = new['arches']
    targets = {name: entry['targets'][arches[0]] for name, entry in new['catalog'].items()}
    common = set.intersection(*(set(t['build_requires']) for t in targets.values()))
    needed = set.union(*(set(t['build_requires']) for t in targets.values()))
    # The two initial waves have identical ordering inputs. Only retain
    # capabilities that can affect this graph, and factor out the native profile.
    for snapshot in (old, new):
        assert snapshot['wave'] == 0
        assert snapshot['requested'] == sorted(targets)
        assert snapshot['policy'] == new['policy'] and not snapshot['blocked']
        assert snapshot['arches'] == arches
        for arch in arches:
            for name, target in targets.items():
                assert snapshot['catalog'][name]['targets'][arch] == target
                assert target['candidate_repository'] == {'exclude': []}
                assert target['sources'] == [name]
            # Omit baseline RPMs only when all edges they could add are already present.
            for rpm in snapshot['baseline'][arch]:
                assert needed.intersection(rpm['provides']) <= set(targets[rpm['source']]['provides'])
    assert new['pending'] == sorted(targets)
    # Keep the actual late repair, including both consumed and current views.
    consumer = 'eternal-base'
    provider = 'dnf5'
    assert (repair['wave'], final['wave']) == (11, 12)
    for snapshot in (repair, final):
        assert snapshot['arches'] == arches and snapshot['policy'] == new['policy']
        for arch in arches:
            assert provider in snapshot['catalog'][consumer]['targets'][arch]['requires']
    assert sorted(repair['reasons'][consumer]) == sorted(
        f'{provider} changed public inputs on {arch}' for arch in arches)
    assert repair['pending'] == [consumer] and not final['pending']
    assert not repair['blocked'] and repair.get('wave_start', 0) == 0
    assert provider in targets[consumer]['requires']
    assert provider not in repair['builds'][consumer]['view']
    assert final['builds'][consumer]['view'][provider] == repair['interfaces'][provider]
    return {
        'arches': arches, 'policy': new['policy'], 'common': sorted(common),
        'recipes': {name: {'requires': sorted(set(t['build_requires']) - common),
                           'provides': sorted(needed.intersection(t['provides']))}
                    for name, t in sorted(targets.items())},
        'ordered': old['pending'], 'build_release': new['build_release'],
        'repair': {'wave': repair['wave'], 'build_release': repair['build_release'],
                   'baseline': repair['baseline_interfaces'][provider],
                   'current': repair['interfaces'][provider],
                   'reasons': [reason.replace('changed public inputs', 'changed build inputs')
                               for reason in repair['reasons'][consumer]]},
    }


if __name__ == '__main__':
    data = capture(Path(sys.argv[1]))
    Path(__file__).with_name('production.yaml').write_text(
        yaml.safe_dump(data, default_flow_style=None, sort_keys=False, width=120))
