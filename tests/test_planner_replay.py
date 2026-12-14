"""Replay recorded decisions with the real planner and no repositories or builders."""

import argparse
from copy import deepcopy
import importlib.util
from itertools import product
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests/fixtures/planner'
SPEC = importlib.util.spec_from_file_location('transaction', ROOT / 'scripts/build-transaction.py')
TX = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(TX)


def replay(state, waiting, results):
    """Use recorded resolver outcomes. Reject unexpected or repeated probes."""
    remaining = dict(results)

    def resolve(rpmx, recipe, arch, repository, cache, output, release):
        name = recipe.parent.name
        evidence = args.state.parent / 'readiness' / f'wave-{state["wave"]}' / name / arch
        snapshot = view.return_value.resolve().as_uri()
        expected = (TX.RPMX, ROOT / 'packages' / name / 'package.yaml', snapshot, args.cache,
                    evidence, state['build_release'] + state['wave'])
        actual = (rpmx, recipe, repository, cache, output, release)
        if actual != expected:
            raise AssertionError(f'{name}/{arch} resolver arguments: {actual!r} != {expected!r}')
        return remaining.pop((name, arch))

    with tempfile.TemporaryDirectory() as temporary, patch.object(TX, 'frozen_view', return_value=Path('/snapshot')) as view, \
            patch.object(TX.recipe_inputs, 'resolve', side_effect=resolve), patch('sys.stderr'):
        args = argparse.Namespace(state=Path(temporary) / 'state.json', cache=Path(temporary) / 'cache')
        ready = TX.select_wave(state, args, waiting)
        view.assert_called_once()
    if remaining:
        raise AssertionError(f'unused resolution evidence: {sorted(remaining)}')
    return ready


class ProductionReplay(unittest.TestCase):
    def setUp(self):
        self.data = yaml.safe_load((FIXTURES / 'production.yaml').read_text())
        self.arches = self.data['arches']
        self.state = dict(arches=self.arches, policy=self.data['policy'], wave=0,
                          build_release=self.data['build_release'],
                          catalog={}, baseline={arch: [] for arch in self.arches}, builds={})
        for name, recipe in self.data['recipes'].items():
            target = dict(build_requires=self.data['common'] + recipe['requires'], sources=[name],
                          outputs=[dict(name=name, provides=recipe['provides'])], candidate_repository={'exclude': []})
            self.state['catalog'][name] = {'targets': {arch: deepcopy(target) for arch in self.arches}}

    def test_first_wave_before_and_after_resolution_first_scheduling(self):
        waiting = set(self.state['catalog'])
        # #95 gated the first wave with the ordering rule still used for repairs.
        self.assertEqual(TX.ready_packages(self.state, waiting), self.data['ordered'])
        # #96 successfully resolved every requested recipe on each architecture.
        self.assertEqual(len(waiting), 119)
        self.assertEqual(len(self.data['ordered']), 56)
        passed = dict.fromkeys(product(waiting, self.arches), None)  # No resolver diagnostic.
        self.assertEqual(replay(self.state, waiting, passed), sorted(waiting))
        self.assertEqual(self.state['blocked'], {})

    def test_late_dnf5_change_rebuilds_eternal_base_once(self):
        repair = self.data['repair']
        state = self.state
        state['catalog'] = {name: state['catalog'][name] for name in ('dnf5', 'eternal-base')}
        for name, entry in state['catalog'].items():
            for target in entry['targets'].values():
                target.update(requires=['dnf5'] if name == 'eternal-base' else [],
                              outputs=[dict(name=name, provides=[name])])
        state.update(wave=repair['wave'], wave_start=0, build_release=repair['build_release'],
                     baseline_interfaces={'dnf5': repair['baseline']}, interfaces={'dnf5': repair['current']})
        consumer = state['builds']['eternal-base'] = {
            'view': {}, 'targets': {arch: dict(consumed=[], requires=[], rpms=[]) for arch in self.arches}}
        reasons = TX.next_packages(state)
        self.assertEqual(reasons, {'eternal-base': repair['reasons']})
        passed = dict.fromkeys(product(reasons, self.arches), None)
        self.assertEqual(replay(state, set(reasons), passed), ['eternal-base'])
        self.assertEqual(state['blocked'], {})
        consumer['view'] = {'dnf5': repair['current']}
        self.assertEqual(TX.next_packages(state), {})


class BootstrapReplay(unittest.TestCase):
    def setUp(self):
        self.data = yaml.safe_load((FIXTURES / 'bootstrap.yaml').read_text())
        self.arch = self.data['arch']

        self.stages = {stage['name']: stage for stage in self.data['stages']}
        spec = importlib.util.spec_from_file_location('artifacts', ROOT / 'scripts/package-artifacts.py')
        self.artifacts = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.artifacts)

    def test_recorded_bootstrap_provenance(self):
        # These revisions identify the historical experiment even after rpmx advances.
        self.assertEqual(self.data['commit'], 'f350a9e837bbcdc5fa1e69fd386970c6439a5c5a')
        self.assertEqual(self.data['rpmx'], 'dcd7cb77e6071dae7736ff5bf29e2eabf59192c7')
        sources = self.data['source_sha256']
        self.assertLessEqual({'bootstrap.yaml', 'catalog.json', 'verified.log',
                              'smoke/test-0/wave.json', 'smoke/test-1/wave.json'}, sources.keys())
        for checksum in sources.values():
            self.assertRegex(checksum, r'^[0-9a-f]{64}$')

    def snapshot(self):
        snapshots = {self.data['seed']: {}}
        for name, stage in self.stages.items():
            self.assertLessEqual(set(stage['inputs']), snapshots.keys())
            for package, item in stage['consumed'].items():
                self.assertIn(item['repository'], stage['inputs'])
                version = item['evr'].split(':')[-1]
                filename = f'{package}-{version}.{self.arch}.rpm'
                self.assertEqual(snapshots[item['repository']][filename], item['checksum'])
            snapshots[name] = stage['outputs']
        self.assertEqual(sum(s['additional_seed_rpms'] for s in self.stages.values()), 105)
        self.assertEqual(len(snapshots['go-selfhost']), 6)
        return snapshots

    def test_coreutils_receipt_requires_the_verified_make_checksum(self):
        locked = self.stages['utilities']['consumed']['make'].copy()
        verified = locked['checksum']
        receipt = dict(roots_complete=True, inputs=[dict(root='build', checksum=verified)])
        inputs = {'root': {'packages': {self.arch: [locked]}}}
        locked['checksum'] = self.data['rejected_make']
        with self.assertRaisesRegex(ValueError, 'differ from locked build inputs'):
            self.artifacts.verify_build_receipt('coreutils', receipt, inputs)
        locked['checksum'] = verified
        self.artifacts.verify_build_receipt('coreutils', receipt, inputs)

    def transaction(self, names, missing):
        catalog = {}
        for name in names:
            outputs = [dict(name=o, provides=[o]) for o in self.data['outputs'][name]]
            target = dict(build_requires=missing.get(name, []), sources=[name],
                          outputs=outputs, candidate_repository={'exclude': []})
            catalog[name] = {'targets': {self.arch: target}}
        return dict(arches=[self.arch], policy={}, wave=0, build_release=1,
                    catalog=catalog, baseline={self.arch: []}, builds={})

    def test_bootstrap_discovery_matches_both_recordings(self):
        arch = self.arch
        waiting = set(self.data['outputs'])
        state = self.transaction(waiting, self.data['missing'])
        targets = {name: recipe['targets'][arch] for name, recipe in state['catalog'].items()}
        decision = TX.bootstrap_wave(arch, targets, waiting, set(), lambda name, arch: None)
        self.assertEqual(decision['ready'], self.data['ready'])
        self.assertEqual(decision['missing'], self.data['missing'])
        self.assertEqual(decision['unresolved'], {})

        smoke = self.data['smoke']
        targets['rpm']['build_requires'] = smoke['before']
        stalled = TX.bootstrap_wave(arch, targets, {'rpm'}, set(smoke['binaries']),
                                    lambda *args: self.fail('probed a blocked recipe'))
        self.assertEqual(stalled['ready'], [])
        self.assertEqual(stalled['missing'], {'rpm': smoke['after']})

    def test_bootstrap_distinguishes_solver_conflicts_from_operational_errors(self):
        arch = self.arch
        targets = {'scdoc': {'build_requires': ['make']}}
        conflict = {'message': 'incompatible make'}
        result = TX.bootstrap_wave(arch, targets, set(targets), {'make'}, lambda *args: conflict)
        self.assertEqual(result['unresolved'], {'scdoc': conflict})
        self.assertEqual(result['missing'], {})
        self.assertEqual(result['ready'], [])

        def broken(*args):
            raise OSError('repository could not be read')

        with self.assertRaisesRegex(RuntimeError, 'repository could not be read'):
            TX.bootstrap_wave(arch, targets, set(targets), {'make'}, broken)

    def test_downstream_plan(self):
        missing = self.data['missing']
        waiting = set(self.data['outputs'])
        state = self.transaction(waiting, missing)
        results = {(name, self.arch): {'missing': missing[name]} if name in missing else None
                   for name in waiting}
        self.assertEqual(replay(state, waiting, results), self.data['ready'])
        self.assertEqual(len(self.data['ready']), 33)
        self.assertEqual(set(state['blocked']), set(missing))
        self.assertIn('scdoc', state['blocked']['rpm']['providers'])
        self.assertIn('rpm', state['blocked']['dnf5']['providers'])
        target = state['catalog']['dnf5']['targets'][self.arch]
        target['build_requires'] = [cap for cap in target['build_requires'] if cap != 'rpm-devel']
        self.assertNotIn('rpm', TX.build_dependencies(state, 'dnf5', self.arch))

    def test_smoke_run_progress_then_stall(self):
        arch = self.arch
        smoke = self.data['smoke']
        snapshots = self.snapshot()
        for package, checksum in smoke['inputs'].items():
            self.assertTrue(any(filename.startswith(package + '-') and digest == checksum
                                for outputs in snapshots.values() for filename, digest in outputs.items()))
        waiting = {'rpm', 'scdoc'}
        state = self.transaction(waiting, {'rpm': smoke['before']})
        results = {('scdoc', arch): None, ('rpm', arch): {'missing': smoke['before']}}
        self.assertEqual(replay(state, waiting, results), ['scdoc'])
        self.assertEqual(state['blocked']['rpm']['providers'], ['scdoc'])

        # Capture hashed both sets of RPM bytes. Only the digests travel with the replay.
        outputs = state['catalog']['scdoc']['targets'][arch]['outputs']
        self.assertEqual({o['name'] for o in outputs}, set(smoke['binaries']))
        for name, hashes in smoke['binaries'].items():
            self.assertEqual(hashes['built'], hashes['published'], name)
        state['wave'] += 1
        rpms = [dict(output, source='scdoc') for output in outputs]
        state['builds']['scdoc'] = {'targets': {arch: {'rpms': rpms}}}
        available = {cap for rpm in rpms for cap in rpm['provides']}
        remaining = sorted(set(smoke['before']) - available)
        self.assertEqual(remaining, smoke['after'])
        with self.assertRaisesRegex(ValueError, 'no buildable package'):
            replay(state, {'rpm'}, {('rpm', arch): {'missing': remaining}})
        self.assertEqual(state['blocked']['rpm']['targets'][arch]['missing'], ['cmake', 'gcc-c++', 'python3'])


class FingerprintReplay(unittest.TestCase):
    def test_published_shell_symlink_and_license_match_both_reference_digests(self):
        data = yaml.safe_load((FIXTURES / 'fingerprint.yaml').read_text())
        self.assertEqual(TX.fingerprint([data['record']]), data['normal'])
        self.assertEqual(TX.fingerprint([data['record']], all_files=True), data['policy'])


class ToolReplay(unittest.TestCase):
    def test_rebuilds_after_the_four_reproducibility_updates(self):
        data = yaml.safe_load((FIXTURES / 'tools.yaml').read_text())
        installed = {name: group['installed'] for group in data['groups'] for name in group['consumers']}
        self.assertEqual(len(installed), 119)
        state = dict(arches=list(TX.ARCHES), catalog={name: {'targets': {}} for name in installed},
                     published={'locked': {}, 'consumed': {}}, builds={}, baseline={}, policy={},
                     interfaces={}, baseline_interfaces={}, surfaces={})
        for arch in TX.ARCHES:
            state['baseline'][arch] = []
            providers = data['changes'][arch]
            for provider, rpms in providers.items():
                for index, key in enumerate(('baseline_interfaces', 'interfaces')):
                    identity = f'{arch}/{provider}/{index}'
                    state[key].setdefault(provider, {})[arch] = identity
                    # Equal fields have been omitted from the recording.
                    view = state['surfaces'][identity] = {}
                    for rpm, changes in rpms.items():
                        view[rpm] = dict(arch=arch, provides=[rpm], contract='', abi='', incorporated='', tools='')
                        view[rpm].update({kind: pair[index] for kind, pair in changes.items()})
            for name, names in installed.items():
                outputs = [{'name': rpm, 'provides': [rpm]} for rpm in providers.get(name, {})]
                state['catalog'][name]['targets'][arch] = dict(sources=[name], requires=[], build_requires=[],
                                                               candidate_repository=None, outputs=outputs)
                locked = {p: sorted(set(names) & rpms.keys()) for p, rpms in providers.items() if set(names) & rpms.keys()}
                self.assertEqual(sorted(n for group in locked.values() for n in group), names)
                state['published']['locked'].setdefault(name, {})[arch] = locked
                state['published']['consumed'].setdefault(name, {})[arch] = sorted(locked)

        # These are hypothetical approvals. Default behaviour still requires tool rebuilds.
        self.assertEqual(len(TX.next_packages(state)), 119)
        reviewed = set()
        for provider, expected in [('binutils', 47), ('python-3.15', 21), ('perl-5.44', 0)]:
            reviewed.add(provider)
            entries = [r for r in data['rules'] if r['provider'] in reviewed]
            state['future_tools'] = TX.tool_transitions(entries, state['catalog'], TX.ARCHES)
            self.assertEqual(len(TX.next_packages(state)), expected)
        state['future_tools'] = [r for r in state['future_tools'] if r['arch'] == 'x86_64']
        reasons = TX.next_packages(state)
        self.assertEqual(len(reasons), 119)
        self.assertTrue(all(r.endswith('on aarch64') for rows in reasons.values() for r in rows))
