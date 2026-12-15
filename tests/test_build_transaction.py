"""Exercise rebuild closure through the same state interface used by workers."""

import argparse
import copy
import errno
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.services import transaction as TX


def fixture():
    catalog = {}
    baseline = {arch: [] for arch in TX.ARCHES}
    for name, requires in [('x', []), ('y', ['x-devel']), ('z', ['y-devel']), ('unrelated', [])]:
        catalog[name] = {'hash': name, 'targets': {arch: {'sources': [name], 'provides': [name, name + '-devel'],
                                          'requires': requires, 'build_requires': requires,
                                          'candidate_repository': {'exclude': []},
                                          'outputs': [{'name': name, 'provides': [name, name + '-devel']}]}
                                    for arch in TX.ARCHES}}
    return {'schema': 3, 'commit': 'commit', 'tree': 'tree', 'arches': list(TX.ARCHES),
            'wave': 0, 'build_release': 1, 'pending': [], 'reasons': {},
            'catalog': catalog, 'baseline': baseline, 'builds': {}, 'interfaces': {},
            'baseline_interfaces': {}, 'policy': {}, 'published': {}, 'requested': []}


def built(state, name, fingerprint, view=None):
    state['baseline_interfaces'][name] = {arch: 'old-' + name for arch in TX.ARCHES}
    state['interfaces'][name] = {arch: fingerprint for arch in TX.ARCHES}
    state['builds'][name] = {'candidate_inputs': [], 'view': copy.deepcopy(view or {}), 'targets': {
        arch: {'requires': [], 'provides': [name + '-devel'], 'consumed': [], 'rpms': [], 'fingerprint': fingerprint} for arch in TX.ARCHES}}


class DependencyLookup(unittest.TestCase):
    def test_runtime_cycle_revisits_intermediate_providers_without_ordering_builds(self):
        state = fixture()
        arch = 'aarch64'
        for recipe in state['catalog'].values():
            for target in recipe['targets'].values():
                target.update(requires=[], build_requires=[])
        state['surfaces'] = {'x1': {'x': {'provides': ['libx.so.1']}},
                             'y1': {'y': {'provides': ['liby.so.1']}}, 'x2': {}, 'y2': {}}
        built(state, 'y', 'y1', {'x': {arch: 'x1'}})
        built(state, 'x', 'x2', state['interfaces'])
        for name, need in [('x', 'liby.so.1'), ('y', 'libx.so.1')]:
            target = state['builds'][name]['targets'][arch]
            target.update(locked={}, requires=[need], rpms=[
                dict(source=name, name=name, provides=[], requires=[need])])
        state['builds']['y']['targets'][arch]['rpms'][0]['provides'] = ['liby.so.1']
        self.assertEqual(TX.next_packages(state), {'y': ['x changed RPM availability (x) on aarch64']})
        self.assertEqual(TX.ready_packages(state, {'x', 'y'}), ['x', 'y'])
        with self.assertRaisesRegex(ValueError, 'aarch64 y.*libx.so.1'):
            TX.verify_capabilities(state)
        built(state, 'y', 'y2', state['interfaces'])
        self.assertEqual(TX.next_packages(state), {'x': ['y changed RPM availability (y) on aarch64']})
        built(state, 'x', 'x2', state['interfaces'])
        self.assertEqual(TX.next_packages(state), {})
        TX.verify_capabilities(state)

    def test_missing_intermediate_history_widens_only_runtime_users(self):
        state = fixture()
        built(state, 'x', 'latest')
        built(state, 'unrelated', 'user', {'x': {'aarch64': 'unknown'}})
        target = state['builds']['unrelated']['targets']['aarch64']
        target.update(locked={}, requires=['plugin'])
        self.assertEqual(TX.next_packages(state)['unrelated'], ['x changed build inputs on aarch64'])
        target['requires'] = []
        self.assertNotIn('unrelated', TX.next_packages(state))

    def test_index_separates_architectures_and_removed_and_filtered_outputs(self):
        state = fixture()
        arch = 'x86_64'
        state['baseline'][arch].extend([
            dict(source='x', name='x-retired', provides=['gone'], requires=[]),
            dict(source='x', name='x', provides=['hidden'], requires=[]),
            dict(source='y', name='y', provides=['hidden'], requires=[]),
        ])
        target = state['catalog']['unrelated']['targets'][arch]
        target.update(build_requires=['gone', 'hidden'], candidate_repository={'exclude': ['x']})
        index = TX.DependencyIndex(state, arch)
        self.assertEqual(index.dependencies('unrelated'), {'x', 'y'})
        self.assertEqual(index.build_dependencies('unrelated'), {'y'})
        self.assertEqual(TX.DependencyIndex(state, 'aarch64').dependencies('unrelated'), set())

    def test_index_includes_candidate_capabilities_and_recorded_indirect_edges(self):
        state = fixture()
        arch = 'x86_64'
        built(state, 'x', 'new')
        state['builds']['x']['targets'][arch]['rpms'] = [
            dict(source='x', name='x', provides=['compiler']),
            dict(source='other', name='x', provides=['foreign'])]
        state['catalog']['unrelated']['targets'][arch]['build_requires'] = ['compiler']
        state['catalog']['z']['targets'][arch]['build_requires'] = ['foreign']
        state['published']['consumed'] = {'unrelated': {arch: ['y', 'unknown']}}
        state['policy'] = {'z': ['unrelated']}
        index = TX.DependencyIndex(state, arch)
        self.assertEqual(index.dependencies('unrelated'), {'x', 'y', 'z'})
        self.assertEqual(index.build_dependencies('unrelated'), {'x', 'z'})
        self.assertNotIn('x', index.build_dependencies('z'))

    def test_new_soname_links_consumer_without_a_declared_edge(self):
        state = fixture()
        built(state, 'x', 'new')
        built(state, 'unrelated', 'consumer')
        state['surfaces'] = {
            'new': {'lib': {'objects': {'lib': dict(soname='libnew.so.2', needed=[])}}},
            'consumer': {'app': {'objects': {'app': dict(needed=['libnew.so.2'])}}},
        }
        self.assertIn('x', TX.DependencyIndex(state, 'x86_64').dependencies('unrelated'))

    def test_invalidations_and_readiness_share_one_inventory_pass_per_arch(self):
        class Inventory(list):
            scans = 0

            def __iter__(self):
                self.scans += 1
                return super().__iter__()

        state = fixture()
        state['baseline'] = {arch: Inventory() for arch in TX.ARCHES}
        built(state, 'x', 'new')
        state['published']['consumed'] = {'unrelated': {arch: ['x'] for arch in TX.ARCHES}}
        indexes = TX.dependency_indexes(state)
        for index in indexes:
            self.assertEqual(index.consumers(), {'x': {'y', 'unrelated'}})
        reasons = TX.next_packages(state, indexes)
        self.assertEqual(set(reasons), {'y', 'unrelated'})
        self.assertEqual(TX.ready_packages(state, set(reasons), indexes), ['unrelated', 'y'])
        _, blocked = TX.decide_wave(state, ['y'], {('y', a): {'error': 'missing'} for a in TX.ARCHES}, indexes)
        self.assertEqual(blocked['y']['providers'], ['x'])
        self.assertEqual([entries.scans for entries in state['baseline'].values()], [1, 1])

    def test_checkpoint_reindexes_secondary_sources_without_persisting_the_index(self):
        state = fixture()
        arch = 'x86_64'
        state['catalog']['x']['targets'][arch]['sources'].append('x-extra')
        state['baseline'][arch] = [
            dict(source='x-extra', name='x', provides=['extra'], requires=[]),
            dict(source='unrelated', name='app', provides=[], requires=['extra']),
        ]
        before = copy.deepcopy(state)
        indexes = TX.dependency_indexes(state)
        index = next(i for i in indexes if i.arch == arch)
        self.assertEqual(index.dependencies('unrelated'), {'x'})
        self.assertEqual(index.build_dependencies('unrelated'), set())
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = Path(tmp) / 'state.json'
            TX.save_state(checkpoint, state)
            restored = TX.load_state(checkpoint)
        self.assertEqual(restored, before)
        restored['catalog']['unrelated']['targets'][arch]['candidate_repository']['exclude'] = ['x*']
        self.assertEqual(TX.DependencyIndex(restored, arch).dependencies('unrelated'), set())
        self.assertEqual(index.dependencies('unrelated'), {'x'})

    def test_refuse_foreign_or_incomplete_indexes(self):
        state = fixture()
        indexes = TX.dependency_indexes(state)
        for invalid in [[], indexes[:1], TX.dependency_indexes(fixture())]:
            with self.assertRaisesRegex(ValueError, 'dependency indexes'):
                TX.next_packages(state, invalid)


class RebuildClosure(unittest.TestCase):
    def test_repeated_wave_refuses_release_churn_without_overwriting_checkpoint(self):
        state = fixture()
        state.update(pending=['x'], reasons={'x': ['selected']})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = argparse.Namespace(state=root / 'state.json', artifacts=root, final=False)
            TX.write(args.state, state)
            record = {'view': {}, 'binaries': {'x.rpm': 'checksum'}, 'consumed': []}
            rpm = dict(name='x', source='x', arch='noarch', file='x.rpm', sha256='a' * 64,
                       provides=['x-devel'], requires=[], contract=[], payload=[['/usr/include/x.h', 'same']])
            with (patch.object(TX, 'checked_binaries', return_value=record),
                  patch.object(TX, 'inspect_rpm', return_value=rpm),
                  patch.object(TX, 'baseline_interface', return_value='old'),
                  patch.object(TX, 'next_packages', return_value={'x': ['y changed on aarch64']}),
                  patch.object(TX, 'select_wave', return_value=['x']), patch.object(TX, 'emit')):
                TX.advance(args)
                state = TX.load_state(args.state)
                for key, entry in [('bad', {}), ('f' * 64, {'wave': 2, 'packages': {'x': {}}}),
                                   ('f' * 64, {'wave': 1, 'packages': {'unknown': {}}})]:
                    TX.write(args.state, dict(state, closure_history={key: entry}))
                    with self.assertRaisesRegex(ValueError, 'invalid closure history'):
                        TX.load_state(args.state)
                state['build_release'] += 100
                record['view'] = state['interfaces']
                rpm['sha256'] = 'b' * 64
                TX.write(args.state, state)
                original = args.state.read_bytes()
                with self.assertRaisesRegex(ValueError, 'wave 2 repeats wave 1.*y changed on aarch64.*explain x'):
                    TX.advance(args)
                self.assertEqual(args.state.read_bytes(), original)
                rpm['payload'][0][1] = 'different'
                TX.advance(args)
                self.assertEqual(TX.load_state(args.state)['wave'], 2)

    def test_binary_locks_survive_publication_and_are_replaced_per_target(self):
        state = fixture()
        state['published'] = {'consumed': {'y': {'x86_64': ['x']}},
                              'locked': {'y': {'x86_64': {'x': ['x-devel']}}}}
        self.assertEqual(TX.published_locks(state), state['published']['locked'])
        for value in (None, {}, {'x': []}, {'x': ['x', 'x']}, {'x': 'x-devel'}):
            state['published']['locked']['y']['x86_64'] = value
            with self.assertRaisesRegex(ValueError, 'invalid locked RPMs'):
                TX.published_locks(state)
        built(state, 'y', 'new')
        self.assertEqual(TX.published_locks(state), {})
        state['builds']['y']['targets']['aarch64']['locked'] = {}
        self.assertEqual(TX.published_locks(state), {'y': {'aarch64': {}}})

    def test_export_checks_locked_names_against_provider_inventories(self):
        state = fixture()
        built(state, 'y', 'new')
        target = state['builds']['y']['targets']['x86_64']
        for provider in ('unknown', 'x'):
            target.update(consumed=[provider], locked={provider: ['x-tool']})
            with self.assertRaisesRegex(ValueError, 'locked RPMs'):
                TX.published_locks(state)
        state['baseline']['x86_64'] = [{'name': 'x-tool', 'source': 'x'}]
        self.assertEqual(TX.published_locks(state)['y']['x86_64'], {'x': ['x-tool']})
        state['baseline']['x86_64'] = []
        built(state, 'x', 'new')
        state['builds']['x']['targets']['x86_64']['rpms'] = [{'name': 'x-tool'}]
        self.assertEqual(TX.published_locks(state)['y']['x86_64'], {'x': ['x-tool']})

    def test_archive_metadata_does_not_rebuild_consumers_but_contents_and_order_do(self):
        def archive(entries, timestamp, owner):
            data = b'!<arch>\n'
            for name, content in entries:
                data += f'{name:<16}{timestamp:<12}{owner:<6}{owner:<6}{"100644":<8}{len(content):<10}`\n'.encode()
                data += content + (b'\n' if len(content) % 2 else b'')
            return io.BytesIO(data)
        entries = [('/', b'symbol index'), ('one.o/', b'object code'), ('two.o/', b'other code')]
        first = TX.archive_fingerprint(archive(entries, 100, 0))
        self.assertEqual(first, TX.archive_fingerprint(archive(entries, 200, 65534)))
        self.assertNotEqual(first, TX.archive_fingerprint(archive(entries[::-1], 100, 0)))
        self.assertNotEqual(first, TX.archive_fingerprint(archive([*entries[:2], ('two.o/', b'new code')], 100, 0)))
        with self.assertRaisesRegex(ValueError, 'truncated'):
            TX.archive_fingerprint(io.BytesIO(archive(entries, 100, 0).getvalue()[:-3]))

    def test_archive_fingerprint_preserves_linker_scripts_and_rejects_bad_members(self):
        script = b'GROUP ( libc.so libc_nonshared.a )'
        self.assertEqual(TX.archive_fingerprint(io.BytesIO(script)), hashlib.sha256(script).hexdigest())
        for member in (b'short', b' ' * 58 + b'xx', b' ' * 48 + b'-1        `\n',
                       b' ' * 48 + b'invalid   `\n'):
            with self.subTest(member=member), self.assertRaises(ValueError):
                TX.archive_fingerprint(io.BytesIO(b'!<arch>\n' + member))

    def test_build_order_uses_root_filters_and_not_runtime_dependencies(self):
        state = fixture()
        for arch in TX.ARCHES:
            for package, requires in [('x', []), ('y', ['compiler']), ('z', ['compiler'])]:
                target = state['catalog'][package]['targets'][arch]
                target.update(build_requires=requires, candidate_repository={'exclude': ['x*']},
                              outputs=[{'name': package, 'provides': [package, 'compiler']}])
            # x and y advertise the same compiler, but this root excludes x.
            # y's output has a runtime edge to z; it does not build with z.
            state['catalog']['y']['targets'][arch]['build_requires'] = []
            state['catalog']['y']['targets'][arch]['requires'] = ['z-devel']
        self.assertEqual(TX.DependencyIndex(state, 'x86_64').build_dependencies('z'), {'y'})
        self.assertEqual(TX.ready_packages(state, {'x', 'y', 'z'}), ['x', 'y'])

    def test_seed_only_root_cannot_wait_for_candidates_it_does_not_use(self):
        state = fixture()
        for arch in TX.ARCHES:
            target = state['catalog']['x']['targets'][arch]
            target.update(build_requires=['y-devel'], candidate_repository=None,
                          outputs=[{'name': 'x', 'provides': ['x-devel']}])
        self.assertEqual(TX.DependencyIndex(state, 'x86_64').build_dependencies('x'), set())
        self.assertEqual(TX.ready_packages(state, {'x', 'y'}), ['x'])

    def test_excluded_alternative_provider_does_not_invalidate_consumers(self):
        state = fixture()
        for arch in TX.ARCHES:
            state['catalog']['z']['targets'][arch].update(
                requires=['libcompiler.so.1'], candidate_repository={'exclude': ['x*']})
            for provider in ['x', 'y']:
                target = state['catalog'][provider]['targets'][arch]
                target['outputs'] = [{'name': provider, 'provides': [provider]}]
                state['baseline'][arch].append({'name': provider, 'source': provider,
                                               'provides': ['libcompiler.so.1'], 'requires': []})
        built(state, 'z', 'old-z')
        built(state, 'x', 'new-x')
        self.assertNotIn('z', TX.next_packages(state))
        built(state, 'y', 'new-y')
        self.assertIn('z', TX.next_packages(state))

    def test_recorded_inputs_and_explicit_policy_still_invalidate_excluded_providers(self):
        state = fixture()
        built(state, 'x', 'new-x')
        for package in ['z', 'unrelated']:
            built(state, package, 'old-' + package)
            for arch in TX.ARCHES:
                state['catalog'][package]['targets'][arch]['candidate_repository'] = None
        state['builds']['z']['targets']['x86_64']['consumed'] = ['x']
        state['policy']['x'] = ['unrelated']
        reasons = TX.next_packages(state)
        self.assertIn('z', reasons)
        self.assertIn('unrelated', reasons)

    def test_each_wave_records_the_previous_waves_as_its_build_inputs(self):
        state = fixture()
        state.update(schema=3, requested=['x', 'y', 'z'], pending=['x'], reasons={'x': ['selected']}, wave=0)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = argparse.Namespace(state=root / 'state.json', artifacts=root, final=False)
            TX.write(args.state, state)
            for wave, package, following in [(0, 'x', ['y']), (1, 'y', ['z']), (2, 'z', [])]:
                inputs = copy.deepcopy(state['interfaces'])
                rpms = {}
                for arch in TX.ARCHES:
                    directory = TX.binary_directory(root, package, arch, wave)
                    directory.mkdir(parents=True)
                    rpm = directory / f'{package}-1-1.{arch}.rpm'
                    rpm.write_bytes(f'{package} compiled against {inputs} on {arch}'.encode())
                    TX.write(directory / 'source-manifest.json', {
                        'package': package, 'arch': arch, 'view': inputs,
                        'binaries': {rpm.name: TX.digest(rpm)}, 'consumed': sorted(inputs)[-1:],
                    })
                    rpms[rpm] = {
                        'name': package, 'source': package, 'file': rpm.name, 'arch': arch,
                        'sha256': TX.digest(rpm), 'sha512': TX.digest(rpm, 'sha512'),
                        'requires': [], 'provides': [package + '-devel'],
                        'contract': [], 'payload': [[f'/usr/include/{package}.h', 'new']],
                    }
                with patch.object(TX, 'inspect_rpm', side_effect=rpms.__getitem__), \
                     patch.object(TX, 'baseline_interface', return_value='old'), \
                     patch.object(TX, 'select_wave', side_effect=lambda state, args, waiting, indexes=None: TX.ready_packages(state, waiting)):
                    TX.advance(args)
                state = json.loads(args.state.read_text())
                self.assertEqual(state['pending'], following)
                self.assertEqual(state['builds'][package]['view'], inputs)
                self.assertEqual(state['builds'][package]['candidate_inputs'], sorted(inputs))
                self.assertEqual(state['builds'][package]['wave'], wave)
                self.assertEqual(set(inputs), set(['x', 'y', 'z'][:wave]))
            with patch('sys.stdout', new_callable=io.StringIO) as output:
                TX.report(argparse.Namespace(state=args.state, package='y'))
            trace = json.loads(output.getvalue())['packages']['y']['history']
            self.assertEqual([item['wave'] for item in trace], [1])
            edge = trace[0]['decision']['targets']['aarch64']['changed']['x']
            self.assertEqual(edge['consumed'], 'old')
            self.assertEqual(edge['current'], state['interfaces']['x']['aarch64'])
            self.assertEqual(state['builds']['z']['view']['x'], state['interfaces']['x'])
            self.assertEqual(state['builds']['z']['view']['y'], state['interfaces']['y'])

    def test_advance_rejects_a_pending_build_without_architectures(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'state.json'
            path.write_text(json.dumps(dict(fixture(), arches=[], pending=['x'])))
            original = path.read_bytes()
            with self.assertRaisesRegex(ValueError, 'invalid transaction architectures'):
                TX.advance(argparse.Namespace(state=path))
            self.assertEqual(path.read_bytes(), original)

    def test_return_to_published_interface_invalidates_intermediate_consumers(self):
        state = fixture()
        built(state, 'x', 'intermediate')
        built(state, 'y', 'old-y', state['interfaces'])
        built(state, 'x', 'old-x')
        self.assertEqual(set(TX.next_packages(state)), {'y'})
        built(state, 'y', 'old-y', state['interfaces'])
        self.assertEqual(TX.next_packages(state), {})

    def test_removed_output_still_invalidates_previous_consumers(self):
        state = fixture()
        built(state, 'x', 'new-x')
        for arch in TX.ARCHES:
            state['baseline'][arch].append({'source': 'x', 'name': 'x-devel',
                                            'provides': ['x-devel'], 'requires': []})
            state['catalog']['x']['targets'][arch]['outputs'] = [{'name': 'x', 'provides': ['x']}]
        self.assertEqual(set(TX.next_packages(state)), {'y'})

    def test_profile_inputs_invalidate_before_first_build(self):
        state = fixture()
        built(state, 'x', 'new-x')
        state['catalog']['unrelated']['targets']['x86_64']['build_requires'] = ['x-devel']
        self.assertIn('unrelated', TX.next_packages(state))

    def test_published_locks_survive_incremental_transactions_until_replaced(self):
        state = fixture()
        built(state, 'unrelated', 'old-unrelated')
        state['builds']['unrelated']['targets']['aarch64']['consumed'] = ['x']
        state['published'] = {'consumed': {'z': {'x86_64': ['removed', 'x']}}}
        published = TX.published_inputs(state)
        self.assertEqual(published['z'], {'x86_64': ['x']})
        state = fixture()
        state['published'] = {'consumed': published}
        built(state, 'x', 'new-x')
        self.assertEqual(set(TX.next_packages(state)), {'y', 'z', 'unrelated'})
        built(state, 'unrelated', 'old-unrelated')
        self.assertNotIn('unrelated', TX.next_packages(state))
        self.assertEqual(TX.published_inputs(state)['unrelated']['aarch64'], [])

    def test_portable_build_input_capability_invalidates_undeclared_consumer(self):
        state = fixture()
        built(state, 'x', 'new-x')
        state['baseline']['x86_64'] = [
            {'source': 'unrelated', 'name': 'unrelated', 'provides': ['buildinput(component:tool)'], 'requires': []},
            {'source': 'x', 'name': 'x', 'provides': ['rpmx(component:tool)'], 'requires': []},
        ]
        self.assertIn('unrelated', TX.next_packages(state))

    def test_initialisation_backfills_only_missing_published_locks(self):
        recipes = fixture()['catalog']
        previous = {'hashes': {}}
        baseline = [{'source': name} for name in ('x', 'y', 'unrelated')]
        with tempfile.TemporaryDirectory() as temporary, patch.object(TX, 'catalog', return_value=recipes), \
                patch.object(TX, 'read_remote', return_value=previous), patch.object(TX, 'run'), \
                patch.object(TX, 'capture', return_value='tree'), patch.object(TX, 'emit'), \
                patch.object(TX, 'baseline_packages', return_value=baseline), \
                patch.object(TX.provenance, 'load', return_value=[]), patch('yaml.safe_load', return_value={}), \
                patch.object(TX, 'select_wave', side_effect=lambda state, args, waiting, indexes=None: sorted(waiting)):
            def plan(label, selected):
                path = Path(temporary) / label / 'state.json'
                TX.initialise(argparse.Namespace(state=path, published='rolling', base_url='repo',
                              build_release=1, commit='head', packages=json.dumps(selected)))
                return json.loads(path.read_text())['requested']
            self.assertEqual(plan('empty', []), [])
            self.assertEqual(plan('legacy', ['x']), ['unrelated', 'x', 'y'])
            previous['consumed'] = {'y': dict.fromkeys(TX.ARCHES, []), 'unrelated': {'x86_64': []}}
            self.assertEqual(plan('partial', ['x']), ['unrelated', 'x'])
            previous['consumed']['unrelated']['aarch64'] = ['x']
            self.assertEqual(plan('complete', ['x']), ['x'])

    def test_recovery_preserves_manifest_and_publishes_only_verified_locks(self):
        from eternal_build.services.publication import publication_state
        recipes = fixture()['catalog']
        previous = {'commit': 'published', 'hashes': dict.fromkeys(recipes, 'legacy')}
        before = copy.deepcopy(previous)
        baseline = [{'source': n, 'name': n, 'provides': [n], 'requires': []} for n in recipes]
        locks = {name: {a: {'x': ['x']} for a in TX.ARCHES} for name in recipes}
        with (tempfile.TemporaryDirectory() as tmp, patch.object(TX, 'catalog', return_value=recipes),
              patch.object(TX, 'read_remote', return_value=previous), patch.object(TX, 'run'),
              patch.object(TX, 'capture', return_value='tree'), patch.object(TX, 'emit'),
              patch.object(TX, 'baseline_packages', return_value=baseline),
              patch.object(TX.provenance, 'load', return_value=[]), patch('yaml.safe_load', return_value={}),
              patch.object(TX.recovery, 'audited', return_value=True),
              patch.object(TX, 'changed_recipes', return_value=['x']) as changes,
              patch.object(TX.recovery, 'recover', return_value=locks) as recover,
              patch.object(TX, 'select_wave', side_effect=lambda state, args, waiting, indexes=None: sorted(waiting))):
            def plan(label, packages='changed'):
                path = Path(tmp) / label / 'state.json'
                TX.initialise(TX.Initialise(state=path, published='rolling', base_url='repo', arch='all',
                                            build_release=1, commit='head', packages=packages, cache=Path(tmp)))
                return TX.load_state(path)

            self.assertEqual(plan('empty', '[]')['requested'], [])
            recover.assert_not_called()
            state = plan('complete')
            changes.assert_called_with(sorted(recipes), 'published')
            self.assertEqual(state['published'], before)
            for field, value in [('locked', None), ('consumed', {}), ('hashes', {}),
                                 ('locked', {'x': {'x86_64': {}}})]:
                with self.subTest(field=field), patch.dict(state['recovered'], {field: value}):
                    TX.write(Path(tmp) / 'broken.json', state)
                    with self.assertRaisesRegex(ValueError, 'invalid recovered'):
                        TX.load_state(Path(tmp) / 'broken.json')
            broken = copy.deepcopy(state)
            broken['recovered']['locked']['x']['x86_64']['x'] = []
            TX.write(Path(tmp) / 'broken.json', broken)
            with self.assertRaisesRegex(ValueError, 'invalid recovered lock'):
                TX.load_state(Path(tmp) / 'broken.json')
            self.assertEqual(state['requested'], ['x'])
            self.assertIn('x', TX.DependencyIndex(state, 'x86_64').dependencies('unrelated'))
            self.assertEqual(publication_state(state)['hashes']['x'], 'legacy')
            built(state, 'x', 'new-x')
            for target in state['builds']['x']['targets'].values():
                target['locked'] = {}
            published = publication_state(state)
            self.assertEqual(published['hashes'], {n: n for n in recipes})
            self.assertEqual(published['locked']['unrelated'], locks['unrelated'])
            self.assertEqual(published['consumed']['unrelated']['aarch64'], ['x'])
            self.assertEqual(published['locked']['x']['x86_64'], {})
            self.assertEqual(published['consumed']['x']['x86_64'], [])
            del locks['unrelated']['aarch64']
            partial = plan('partial')
            self.assertEqual(partial['requested'], ['unrelated', 'x'])
            self.assertEqual(partial['reasons']['unrelated'], ['missing published input history'])
            self.assertEqual(previous, before)

    def test_malformed_history_is_not_treated_as_provider_names(self):
        state = fixture()
        state['published'] = {'consumed': {'z': {'x86_64': 'xy'}}}
        with self.assertRaisesRegex(ValueError, 'invalid published'):
            TX.next_packages(state)

    def test_local_release_changes_do_not_mask_external_version_floors(self):
        def contract(counter, floor='2-4.eternal+build9', revision=4):
            release = f'{revision}.eternal+build{counter}'
            def query(format):
                if 'PROVIDENAME' in format:
                    return [f'lib\t8\t2-{release}']
                return [f'lib-core\t8\t0:2-{release}', f'other\t12\t{floor}', 'tool\t0\t']
            return TX.dependency_contract(query, ['0', '2', release])
        self.assertEqual(contract(9), contract(10))
        self.assertEqual(contract(9), contract(11, revision=5))
        self.assertNotEqual(contract(9), contract(10, '2-4.eternal+build10'))

    def test_build_inputs_with_no_public_symbols_are_fingerprinted(self):
        def digest(path, content):
            return TX.fingerprint([{'name': 'tool', 'provides': [], 'contract': [],
                                    'payload': [[path, content, '0100755', 'X']]}])
        for path in ('/usr/bin/gcc-16', '/usr/bin/ld.bfd', '/usr/bin/bison', '/usr/libexec/cc1',
                     '/usr/lib64/pkgconfig/zlib.pc', '/usr/lib64/crt1.o', '/usr/lib64/libc.so',
                     '/usr/share/cmake/Modules/Find.cmake', '/usr/lib/python3.14/mesonbuild/main.py'):
            with self.subTest(path=path):
                self.assertNotEqual(digest(path, 'old'), digest(path, 'new'))
        self.assertEqual(digest('/usr/share/doc/foo/news', 'old'), digest('/usr/share/doc/foo/news', 'new'))

    def test_abi_change_selects_consumers_but_not_unrelated_recipes(self):
        state = fixture()
        built(state, 'x', 'new-x')
        self.assertEqual(set(TX.next_packages(state)), {'y'})

    def test_consumer_built_in_same_wave_is_rebuilt_against_new_provider(self):
        state = fixture()
        built(state, 'x', 'new-x')
        built(state, 'y', 'old-y')
        self.assertEqual(set(TX.next_packages(state)), {'y'})
        state['builds']['y']['view'] = copy.deepcopy(state['interfaces'])
        self.assertEqual(TX.next_packages(state), {})

    def test_follow_on_abi_change_rebuilds_transitive_consumers(self):
        state = fixture()
        built(state, 'x', 'new-x')
        prior = copy.deepcopy(state['interfaces'])
        built(state, 'y', 'new-y', prior)
        self.assertEqual(set(TX.next_packages(state)), {'z'})
        built(state, 'z', 'new-z', state['interfaces'])
        self.assertEqual(TX.next_packages(state), {})

    def test_unchanged_interface_does_not_propagate_release_only_changes(self):
        state = fixture()
        built(state, 'x', 'old-x')
        self.assertEqual(TX.next_packages(state), {})
        record = {'name': 'x', 'sha512': 'one', 'provides': ['libx.so.1()(64bit)'],
                  'contract': [['PROVIDE', 'libx.so.1()(64bit)', '0', '']],
                  'payload': [['/usr/lib64/libx.so.1', 'same']]}
        changed = dict(record, sha512='two')
        self.assertEqual(TX.fingerprint([record]), TX.fingerprint([changed]))
        changed = dict(record, contract=[['PROVIDE', 'libx.so.2()(64bit)', '0', '']])
        self.assertNotEqual(TX.fingerprint([record]), TX.fingerprint([changed]))
        changed = dict(record, payload=[['/usr/lib64/libx.so.1', 'different']])
        self.assertNotEqual(TX.fingerprint([record]), TX.fingerprint([changed]))

    def test_generated_runtime_requirements_and_actual_lock_inputs_are_edges(self):
        state = fixture()
        built(state, 'x', 'new-x')
        state['catalog']['y']['targets']['aarch64']['requires'] = []
        state['catalog']['y']['targets']['x86_64']['requires'] = []
        state['baseline']['aarch64'] = [{'name': 'y', 'source': 'y', 'provides': ['y'], 'requires': ['libx.so.1()(64bit)']},
                                        {'name': 'x', 'source': 'x', 'provides': ['libx.so.1()(64bit)'], 'requires': []}]
        self.assertIn('y', TX.next_packages(state))
        state['baseline']['aarch64'] = []
        built(state, 'unrelated', 'old-unrelated')
        state['builds']['unrelated']['targets']['aarch64']['consumed'] = ['x']
        self.assertIn('unrelated', TX.next_packages(state))

    def test_explicit_tool_relationships_are_part_of_the_closure(self):
        state = fixture()
        state['policy'] = {'x': ['unrelated']}
        built(state, 'x', 'new-x')
        self.assertEqual(set(TX.next_packages(state)), {'y', 'unrelated'})

    def test_no_public_payload_has_a_stable_empty_interface(self):
        first = {'name': 'docs', 'provides': [], 'contract': [],
                 'payload': [['/usr/share/doc/tool/libexample.a', 'A'],
                             ['/usr/share/doc/tool/include/example.h', 'B']]}
        self.assertNotEqual(TX.fingerprint([first], all_files=True), TX.fingerprint([]))
        self.assertNotEqual(TX.fingerprint([dict(first, provides=['rpmx(tool)'])]), TX.fingerprint([]))
        self.assertEqual(TX.fingerprint([first]), TX.fingerprint([]))

    def test_changed_dependencies_are_built_before_consumers_need_their_sources(self):
        state = fixture()
        state['requested'] = ['x', 'y', 'z', 'unrelated']
        self.assertEqual(TX.ready_packages(state, set(state['requested'])), ['unrelated', 'x'])
        built(state, 'x', 'old-x')
        built(state, 'unrelated', 'old-unrelated')
        self.assertEqual(TX.ready_packages(state, set(TX.next_packages(state))), ['y'])
        built(state, 'y', 'old-y')
        self.assertEqual(TX.ready_packages(state, set(TX.next_packages(state))), ['z'])

    def test_dependency_cycles_bootstrap_together_before_their_consumers(self):
        state = fixture()
        for arch in TX.ARCHES:
            state['catalog']['x']['targets'][arch]['requires'] = ['y-devel']
            state['catalog']['x']['targets'][arch]['build_requires'] = ['y-devel']
        self.assertEqual(TX.ready_packages(state, {'x', 'y', 'z'}), ['x', 'y'])
        for arch in TX.ARCHES:
            state['catalog']['x']['targets'][arch]['requires'].append('unrelated-devel')
            state['catalog']['x']['targets'][arch]['build_requires'].append('unrelated-devel')
        self.assertEqual(TX.ready_packages(state, {'x', 'y', 'z', 'unrelated'}), ['unrelated'])

    def test_last_wave_refuses_an_unsettled_closure_without_advancing_state(self):
        state = fixture()
        state.update(pending=['x'], reasons={'x': ['selected']}, wave=7)
        built(state, 'x', 'new-x')
        state['builds']['x']['wave'] = 6
        for target in state['builds']['x']['targets'].values():
            target['rpms'] = [{'file': 'x.rpm', 'sha256': 'a' * 64}]
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'state.json'
            TX.write(path, state)
            original = path.read_bytes()
            args = type('Args', (), {'state': path, 'artifacts': Path(temporary), 'final': True})()
            record = {'view': state['interfaces'], 'binaries': {'x.rpm': 'checksum'}, 'consumed': []}
            rpm = {'name': 'x', 'source': 'x', 'arch': 'noarch', 'sha512': 'checksum',
                   'provides': ['x-devel'], 'requires': [],
                   'contract': [['PROVIDE', 'libx.so.2', '0', '']], 'payload': []}
            with patch.object(TX, 'checked_binaries', return_value=record), patch.object(TX, 'inspect_rpm', return_value=rpm), \
                 patch.object(TX, 'select_wave', side_effect=lambda state, args, waiting, indexes=None: TX.ready_packages(state, waiting)):
                with self.assertRaisesRegex(ValueError, 'did not settle'):
                    TX.advance(args)
            self.assertEqual(path.read_bytes(), original)


REPO = TX.repository


class FrozenView(unittest.TestCase):
    def state(self):
        state = fixture()
        state.update(tree='tree', build_release=10, wave=0)
        for entry in state['catalog'].values():
            entry['hash'] = 'recipe-and-profile'
        state['baseline']['x86_64'] = [dict(name='make', evr='1:4.4.1-1.eternal', checksum='old')]
        return state

    def test_snapshot_key_tracks_release_recipe_and_same_version_replacements(self):
        state = self.state()
        initial = REPO.snapshot_key(state)
        for key, value in [('tree', 'other'), ('build_release', 11), ('wave', 1), ('arches', ['aarch64'])]:
            self.assertNotEqual(initial, REPO.snapshot_key(state | {key: value}))
        state['catalog']['x']['hash'] = 'other'
        self.assertNotEqual(initial, REPO.snapshot_key(state))
        state = self.state()
        state['baseline']['x86_64'][0]['checksum'] = 'fresh'
        self.assertNotEqual(initial, REPO.snapshot_key(state))
        state['builds']['x'] = {'targets': {'x86_64': {'rpms': [{'file': 'make.rpm', 'sha256': 'a'}]}}}
        old = REPO.snapshot_key(state)
        state['builds']['x']['targets']['x86_64']['rpms'][0]['sha256'] = 'b'
        self.assertNotEqual(old, REPO.snapshot_key(state))

    def test_frozen_index_ignores_wall_time_but_binds_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            index = root / 'repodata/repomd.xml'
            index.parent.mkdir()

            def assemble(clock, checksum):
                index.write_text(f'<repomd xmlns="http://linux.duke.edu/metadata/repo">'
                                 f'<revision>{clock}</revision><data><checksum>{checksum}</checksum>'
                                 f'<timestamp>{clock}</timestamp></data></repomd>')
                REPO.stamp_index(root, 123)
                self.assertIn('<revision>123</revision>', index.read_text())
                self.assertIn('<timestamp>123</timestamp>', index.read_text())
                return REPO.snapshot_digest(root, 'transaction')

            initial = assemble(1000, 'abc')
            self.assertEqual(initial, assemble(2000, 'abc'))
            self.assertNotEqual(initial, assemble(2000, 'def'))

    def test_snapshot_is_atomic_shared_and_checked_on_reuse(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = (self.state(), root / 'state.json', root / 'artifacts', root / 'cas')

            def assemble(args, state, *, frozen):
                (args.output / 'metadata').write_bytes(b'complete')

            with patch.object(REPO, 'view', side_effect=RuntimeError('failed')):
                with self.assertRaises(RuntimeError):
                    REPO.frozen_view(*args)
            with patch.object(REPO, 'view', side_effect=assemble) as view:
                path = REPO.frozen_view(*args)
                self.assertEqual(REPO.frozen_view(*args, expected=path.name), path)
                view.assert_called_once()
                (path / 'metadata').write_bytes(b'tampered')
                with self.assertRaisesRegex(ValueError, 'contents changed'):
                    REPO.frozen_view(*args, expected=path.name)
                external = root / 'external'
                external.write_bytes(b'complete')
                (path / 'metadata').unlink()
                (path / 'metadata').symlink_to(external)
                with self.assertRaisesRegex(ValueError, 'invalid snapshot entry'):
                    REPO.frozen_view(*args, expected=path.name)
                path.rename(root / 'elsewhere')
                path.symlink_to(root / 'elsewhere', target_is_directory=True)
                with self.assertRaisesRegex(ValueError, 'invalid snapshot directory'):
                    REPO.frozen_view(*args, expected=path.name)

    def test_concurrent_snapshot_publishers_check_the_winner(self):
        from concurrent.futures import ThreadPoolExecutor
        barrier = threading.Barrier(2, timeout=5)

        def assemble(args, state, *, frozen):
            (args.output / 'metadata').write_bytes(b'complete')
            barrier.wait()

        with tempfile.TemporaryDirectory() as temporary, patch.object(REPO, 'view', side_effect=assemble):
            root = Path(temporary)
            args = (self.state(), root / 'state.json', root / 'artifacts', root / 'cas')
            with ThreadPoolExecutor(2) as pool:
                futures = [pool.submit(REPO.frozen_view, *args) for _ in range(2)]
                first, second = [future.result() for future in futures]
            self.assertEqual(first, second)
            self.assertEqual((first / 'metadata').read_bytes(), b'complete')


class RepositoryMetadata(unittest.TestCase):
    @staticmethod
    def response(body):
        response = io.BytesIO(body)
        response.headers = {'Content-Length': str(len(body))}
        return response

    def test_baseline_connection_failures_retry_without_publishing_partial_files(self):
        body = b'verified published RPM'
        entry = {'url': 'https://example.invalid/package.rpm',
                 'checksum': 'sha256:' + hashlib.sha256(body).hexdigest()}
        reset = REPO.urllib.error.URLError(ConnectionResetError('connection reset by peer'))
        unavailable = REPO.urllib.error.HTTPError(entry['url'], 503, 'unavailable', {}, None)
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(REPO, 'open_url', side_effect=[reset, unavailable, self.response(body)]) as request, \
                patch.object(REPO.time, 'sleep') as sleep:
            directory = Path(temporary)
            result = REPO.baseline_rpm(entry, directory)
            self.assertEqual(result.read_bytes(), body)
            self.assertEqual(REPO.baseline_rpm(entry, directory), result)
            self.assertEqual(list(directory.iterdir()), [result])
        self.assertEqual(request.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [15, 45])

    def test_short_http_response_is_retried_and_only_verified_bytes_are_published(self):
        body = b'verified published RPM'
        attempts = []
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            destination = directory / (hashlib.sha256(body).hexdigest() + '.rpm')
            class Handler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    attempts.append(destination.exists())
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body[:4] if len(attempts) == 1 else body)
                    self.close_connection = True

                def log_message(self, *args):
                    pass

            server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                entry = {'url': f'http://127.0.0.1:{server.server_port}/package.rpm',
                         'checksum': 'sha256:' + hashlib.sha256(body).hexdigest()}
                with patch.object(REPO.time, 'sleep') as sleep:
                    self.assertEqual(REPO.baseline_rpm(entry, directory), destination)
                self.assertEqual(attempts, [False, False])
                self.assertEqual(destination.read_bytes(), body)
                self.assertEqual(list(directory.iterdir()), [destination])
                sleep.assert_called_once_with(15)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_repository_retry_limit_and_permanent_http_failures(self):
        url = 'https://example.invalid/state.json'
        reset = REPO.urllib.error.URLError(ConnectionResetError('connection reset by peer'))
        for error, attempts in [(reset, 3),
                                (REPO.urllib.error.HTTPError(url, 404, 'not found', {}, None), 1),
                                (REPO.urllib.error.HTTPError(url, 403, 'forbidden', {}, None), 1),
                                (REPO.urllib.error.URLError('unknown failure'), 1)]:
            with self.subTest(error=error), patch.object(REPO, 'open_url', side_effect=error) as request, \
                    patch.object(REPO.time, 'sleep') as sleep:
                with self.assertRaises(type(error)):
                    REPO.read_remote(url, json.load)
                self.assertEqual(request.call_count, attempts)
                self.assertEqual(sleep.call_count, attempts - 1)

    def test_baseline_integrity_and_storage_failures_do_not_retry(self):
        entry = {'url': 'https://example.invalid/package.rpm',
                 'checksum': 'sha256:' + hashlib.sha256(b'expected bytes').hexdigest()}
        for disk_error in [False, True]:
            with self.subTest(disk_error=disk_error), tempfile.TemporaryDirectory() as temporary, \
                    patch.object(REPO, 'open_url', return_value=self.response(b'other bytes')) as request, \
                    patch.object(REPO.time, 'sleep') as sleep:
                directory = Path(temporary)
                if disk_error:
                    with patch.object(REPO.shutil, 'copyfileobj', side_effect=OSError(errno.ENOSPC, 'disk full')):
                        with self.assertRaises(OSError):
                            REPO.baseline_rpm(entry, directory)
                else:
                    with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
                        REPO.baseline_rpm(entry, directory)
                self.assertEqual(list(directory.iterdir()), [])
                request.assert_called_once()
                sleep.assert_not_called()

    def test_published_json_read_recovers_after_a_connection_reset(self):
        reset = REPO.urllib.error.URLError(ConnectionResetError('connection reset by peer'))
        with patch.object(REPO, 'open_url', side_effect=[reset, self.response(b'{"hashes": {}}')]), \
                patch.object(REPO.time, 'sleep') as sleep:
            self.assertEqual(REPO.read_remote('https://example.invalid/state.json', json.load), {'hashes': {}})
        sleep.assert_called_once_with(15)

    def test_file_baseline_with_a_plus_in_its_release_is_copied_into_the_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'published/x-1-1+build1.rpm'
            source.parent.mkdir()
            source.write_bytes(b'baseline RPM bytes')
            checksum = REPO.digest(source)
            repository = root / 'snapshot'
            (repository / 'repodata').mkdir(parents=True)
            (repository / 'repodata/repomd.xml').write_text('<repomd><data type="primary"><location href="repodata/primary.xml"/></data></repomd>')
            (repository / 'repodata/primary.xml').write_text(f'''<metadata xmlns="http://linux.duke.edu/metadata/common"><package>
              <checksum type="sha256">{checksum}</checksum>
              <location xml:base="{source.parent.as_uri()}" href="{source.name}"/>
              </package></metadata>''')
            rewritten = []
            def modify(*arguments):
                self.assertIn('xmlns="http://linux.duke.edu/metadata/common"', Path(arguments[-2]).read_text())
                self.assertNotIn('ns0:', Path(arguments[-2]).read_text())
                rewritten.append(REPO.ET.parse(arguments[-2]).find('{*}package/{*}location').attrib)
            with patch.object(REPO, 'run', side_effect=modify):
                REPO.localise_repository(repository)
            self.assertEqual(rewritten, [{'href': checksum + '.rpm'}])
            self.assertEqual((repository / (checksum + '.rpm')).read_bytes(), source.read_bytes())

    def test_repository_downloads_identify_the_builder_instead_of_the_blocked_python_agent(self):
        with patch.object(REPO.urllib.request, 'urlopen') as open_url:
            REPO.open_url('https://example.invalid/package.rpm')
        request = open_url.call_args.args[0]
        self.assertEqual(request.get_header('User-agent'), 'eternal-package-builder/1')
        self.assertEqual(open_url.call_args.kwargs['timeout'], 120)

    def test_published_locations_and_source_families_survive_freezing(self):
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary)
            (repository / 'repodata').mkdir()
            (repository / 'repodata/repomd.xml').write_text('<repomd><data type="primary"><location href="repodata/primary.xml"/></data></repomd>')
            (repository / 'repodata/primary.xml').write_text('''<metadata><package>
              <name>libx</name><checksum type="sha256">abc</checksum>
              <location xml:base="https://example.org/rolling/x86_64/" href="libx.rpm"/>
              <format><sourcerpm>x-stream-1-1.src.rpm</sourcerpm>
              <provides><entry name="libx.so.1()(64bit)"/></provides><requires/>
              <conflicts><entry name="alt-x"/></conflicts>
              <obsoletes><entry name="old-x"/></obsoletes></format>
              </package></metadata>''')
            record, = REPO.baseline_packages(repository)
            self.assertEqual(record['exclusions'], ['alt-x', 'old-x'])
            self.assertEqual(record['source'], 'x-stream')
            self.assertEqual(record['url'], 'https://example.org/rolling/x86_64/libx.rpm')
            self.assertEqual(record['checksum'], 'sha256:abc')




class TransactionReuse(unittest.TestCase):
    def snapshot(self, root):
        state = fixture()
        for name in state['catalog']:
            built(state, name, 'current-' + name)
        for name, build in state['builds'].items():
            build.update(wave=3, view=copy.deepcopy(state['interfaces']))
            for arch in TX.ARCHES:
                TX.write(root / 'previous' / TX.readiness_lock(3, name, arch), {'recipe': name, 'target': arch})
                directory = TX.binary_directory(root / 'artifacts', name, arch, 3)
                directory.mkdir(parents=True)
                path = directory / (name + '.rpm')
                path.write_bytes((name + arch).encode())
                TX.write(directory / 'source-manifest.json', {
                    'package': name, 'arch': arch, 'view': build['view'], 'consumed': [],
                    'binaries': {path.name: TX.digest(path)}})
                build['targets'][arch]['rpms'] = [{'file': path.name, 'sha256': TX.digest(path),
                                                     'name': name, 'source': name, 'provides': [name + '-devel']}]
        state.update(schema=3, commit='old', tree='old-tree', wave=4, build_release=100,
                     pending=[], requested=list(state['catalog']), repositories=dict.fromkeys(TX.ARCHES, 'old'))
        previous = root / 'previous/state.json'
        for arch in TX.ARCHES:
            (previous.parent / 'baseline' / arch).mkdir(parents=True)
        TX.write(previous, state)
        return state, argparse.Namespace(previous=previous, state=root / 'new/state.json',
                                         artifacts=root / 'artifacts', commit='new', build_release=200)

    def capture(self, *args):
        if 'status' in args or 'diff' in args:
            return ''
        return {'HEAD': 'new', 'old^{tree}': 'old-tree', 'new^{tree}': 'new-tree'}.get(args[-1], 'policy-blob')

    def test_changed_context_rebuilds_only_its_owner_and_preserves_input_views(self):
        with tempfile.TemporaryDirectory() as temporary:
            before, args = self.snapshot(Path(temporary))
            def inputs(tree, package):
                return 'new' if tree == 'new-tree' and package == 'z' else 'same'
            with patch.object(TX, 'capture', side_effect=self.capture), \
                 patch.object(TX, 'catalog', return_value=before['catalog']), \
                 patch.object(TX, 'build_inputs', side_effect=inputs), \
                 patch.object(TX, 'baseline_packages', return_value=[]), patch.object(TX, 'emit'), \
                 patch.object(TX, 'select_wave', side_effect=lambda state, args, waiting, indexes=None: TX.ready_packages(state, waiting)):
                TX.reuse(args)
            state = json.loads(args.state.read_text())
            self.assertEqual(state['pending'], ['z'])
            self.assertEqual(state['invalidated'], ['z'])
            for field in ('builds', 'interfaces'):
                self.assertEqual(state[field], {k: v for k, v in before[field].items() if k != 'z'})
            self.assertEqual(state['reused_from']['packages'], ['unrelated', 'x', 'y'])
            self.assertEqual(state['wave_start'], 4)
            self.assertNotIn('repositories', state)

    def test_changed_recipe_cannot_seed_itself_from_a_previous_pr_head(self):
        with tempfile.TemporaryDirectory() as temporary:
            before, args = self.snapshot(Path(temporary))
            recipes = copy.deepcopy(before['catalog'])
            recipes['z']['hash'] = 'now-self-hosting'
            for target in recipes['z']['targets'].values():
                target['build_requires'] = ['z']
            available = set()

            def snapshot(state, *args, **kwargs):
                available.update(state['builds'])
                return Path(temporary)

            def resolve(*args):
                if 'z' not in available:
                    return {'code': 'RPMX-ROOT-007', 'message': 'missing z'}

            with (patch.object(TX, 'capture', side_effect=self.capture),
                  patch.object(TX, 'catalog', return_value=recipes),
                  patch.object(TX, 'build_inputs', return_value='same'),
                  patch.object(TX, 'baseline_packages', return_value=[]),
                  patch.object(TX, 'frozen_view', side_effect=snapshot),
                  patch.object(TX.recipe_inputs, 'resolve', side_effect=resolve)):
                with self.assertRaisesRegex(ValueError, 'compatible seed') as failure:
                    TX.reuse(args)
            self.assertIn('missing z', str(failure.exception))
            self.assertEqual(available, {'x', 'y', 'unrelated'})
            self.assertFalse(args.state.exists())

    def test_removed_provider_evicts_consumers_even_after_an_intermediate_rebuild(self):
        with tempfile.TemporaryDirectory() as temporary:
            state, args = self.snapshot(Path(temporary))
            # z consumed y when y depended on x. A later y no longer uses x.
            z = state['builds']['z']
            z['candidate_inputs'] = ['x', 'y']
            z['targets']['aarch64']['consumed'] = ['y']
            path = TX.binary_directory(args.artifacts, 'z', 'aarch64', 3) / 'source-manifest.json'
            TX.write(path, {**json.loads(path.read_text()), 'consumed': ['y']})
            TX.write(args.previous, state)
            (args.previous.parent / TX.readiness_lock(3, 'x', 'x86_64')).unlink()
            with (patch.object(TX, 'capture', side_effect=self.capture),
                  patch.object(TX, 'catalog', return_value=state['catalog']),
                  patch.object(TX, 'build_inputs', return_value='same'),
                  patch.object(TX, 'baseline_packages', return_value=[]), patch.object(TX, 'emit'),
                  patch.object(TX, 'select_wave', return_value=['x'])):
                TX.reuse(args)
            restored = TX.load_state(args.state)
            self.assertEqual(restored['invalidated'], ['x', 'z'])
            self.assertEqual(set(restored['builds']), {'y', 'unrelated'})
            self.assertFalse((args.state.parent / TX.readiness_lock(3, 'z', 'aarch64')).exists())

    def test_resume_rechecks_recipe_hash_even_when_git_inputs_match(self):
        with tempfile.TemporaryDirectory() as temporary:
            before, args = self.snapshot(Path(temporary))
            recipes = copy.deepcopy(before['catalog'])
            recipes['z']['hash'] = 'new-hash'
            with (patch.object(TX, 'capture', side_effect=self.capture),
                  patch.object(TX, 'catalog', return_value=recipes),
                  patch.object(TX, 'build_inputs', return_value='same'),
                  patch.object(TX, 'baseline_packages', return_value=[]),
                  patch.object(TX, 'emit'), patch.object(TX, 'select_wave', return_value=['z'])):
                TX.reuse(args)
            state = json.loads(args.state.read_text())
            self.assertEqual(state['invalidated'], ['z'])
            self.assertNotIn('z', state['reused_from']['packages'])

    def test_explicit_resume_rejects_changed_checkpoint_inputs_before_copying(self):
        with tempfile.TemporaryDirectory() as temporary:
            _, args = self.snapshot(Path(temporary))

            def capture(*command):
                if 'diff' in command:
                    self.assertIn('profiles', command)
                    return 'profiles/eternal.profile.yaml'
                return self.capture(*command)

            with patch.object(TX, 'capture', side_effect=capture), self.assertRaisesRegex(ValueError, 'checkpoint inputs changed'):
                TX.reuse(args)
            self.assertFalse(args.state.parent.exists())

    def test_interrupted_resume_can_retry_without_mixing_baselines(self):
        with tempfile.TemporaryDirectory() as temporary:
            before, args = self.snapshot(Path(temporary))
            with (patch.object(TX, 'capture', side_effect=self.capture),
                  patch.object(TX, 'catalog', return_value=before['catalog']),
                  patch.object(TX, 'build_inputs', return_value='same'),
                  patch.object(TX, 'baseline_packages', return_value=[]),
                  patch.object(TX, 'emit')):
                with patch.object(TX, 'save_state', side_effect=OSError('disk full')), self.assertRaises(OSError):
                    TX.reuse(args)
                self.assertFalse(args.state.exists())
                self.assertFalse((args.state.parent / 'baseline').exists())
                self.assertFalse((args.state.parent / 'readiness').exists())
                self.assertTrue((args.previous.parent / 'baseline').is_dir())
                TX.reuse(args)
                self.assertEqual(TX.load_state(args.state)['builds'], before['builds'])

    def test_resume_preserves_original_locks_and_retries_missing_targets(self):
        with tempfile.TemporaryDirectory() as temporary:
            before, args = self.snapshot(Path(temporary))
            (args.previous.parent / TX.readiness_lock(3, 'z', 'aarch64')).unlink()
            with (patch.object(TX, 'capture', side_effect=self.capture),
                  patch.object(TX, 'catalog', return_value=before['catalog']),
                  patch.object(TX, 'build_inputs', return_value='same'),
                  patch.object(TX, 'baseline_packages', return_value=[]), patch.object(TX, 'emit'),
                  patch.object(TX, 'select_wave', side_effect=lambda state, args, waiting, indexes=None: sorted(waiting))):
                TX.reuse(args)
            restored = TX.load_state(args.state)
            self.assertEqual(restored['pending'], ['z'])
            for arch in TX.ARCHES:
                self.assertFalse((args.state.parent / TX.readiness_lock(3, 'z', arch)).exists())
                for package in ('x', 'y', 'unrelated'):
                    path = TX.readiness_lock(3, package, arch)
                    self.assertEqual((args.previous.parent / path).read_bytes(), (args.state.parent / path).read_bytes())

    def test_tampered_candidate_is_rejected_before_new_state_is_written(self):
        with tempfile.TemporaryDirectory() as temporary:
            before, args = self.snapshot(Path(temporary))
            next(args.artifacts.rglob('*.rpm')).write_bytes(b'tampered')
            with patch.object(TX, 'capture', side_effect=self.capture), \
                 patch.object(TX, 'catalog', return_value=before['catalog']), \
                 patch.object(TX, 'build_inputs', return_value='same'), \
                 patch.object(TX, 'baseline_packages', return_value=[]):
                with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
                    TX.reuse(args)
            self.assertFalse(args.state.exists())

    def test_rebased_tree_and_transport_changes_do_not_change_build_inputs(self):
        import subprocess
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            def git(*args):
                return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()
            git('init', '--quiet')
            for name in ['packages/x/package.yaml', 'packages/x/files/context', 'profiles/root.yaml',
                         'scripts/package-artifacts.py', 'scripts/actions-build.py', '.rpmx-revision',
                         'scripts/eternal_build/domain/model.py', 'scripts/eternal_build/evidence/fingerprints.py']:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('original')
            def commit():
                git('add', '.')
                git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                    '-c', 'commit.gpgsign=false', 'commit', '--quiet', '--allow-empty', '-m', 'test')
                return git('rev-parse', 'HEAD^{tree}')
            old = commit()
            (root / 'scripts/actions-build.py').write_text('new transport')
            (root / 'scripts/eternal_build/domain/model.py').write_text('changed scheduling view')
            transport = commit()
            with patch.object(TX, 'ROOT', root):
                original = TX.build_inputs(old, 'x')
                self.assertEqual(original, TX.build_inputs(transport, 'x'))
                for filename in ['packages/x/files/context', 'profiles/root.yaml',
                                 'scripts/package-artifacts.py', 'scripts/eternal_build/evidence/fingerprints.py', '.rpmx-revision']:
                    path = root / filename
                    path.write_text('changed')
                    changed = commit()
                    self.assertEqual(original != TX.build_inputs(changed, 'x'), filename.startswith('packages/'), filename)
                    self.assertEqual(bool(git('diff', '--name-only', old, changed, '--', *TX.CHECKPOINT_INPUTS)),
                                     not filename.startswith(('packages/', 'scripts/package-artifacts')), filename)
                    path.write_text('original')
                    commit()

    def test_resume_retries_pending_without_selecting_every_unbuilt_recipe(self):
        with tempfile.TemporaryDirectory() as temporary:
            state, args = self.snapshot(Path(temporary))
            del state['builds']['unrelated'], state['interfaces']['unrelated'], state['repositories']
            state.update(pending=['z'], reasons={'z': ['stale input']}, requested=['x', 'y', 'z'], wave_start=1,
                         closure_history={'a' * 64: {'wave': 4, 'packages': {'z': {'action': 'build'}}}})
            TX.write(args.previous, state)
            with (patch.object(TX, 'capture', side_effect=self.capture),
                  patch.object(TX, 'catalog', return_value=state['catalog']),
                  patch.object(TX, 'build_inputs', return_value='same'),
                  patch.object(TX, 'baseline_packages', return_value=[]), patch.object(TX, 'emit'),
                  patch.object(TX, 'select_wave', side_effect=lambda state, args, waiting, indexes=None: sorted(waiting))):
                TX.reuse(args)
            restored = TX.load_state(args.state)
            self.assertEqual(restored['pending'], ['z'])
            self.assertEqual(restored['wave_start'], 1)
            self.assertEqual(restored['closure_history'], state['closure_history'])
            self.assertEqual(restored['wave'], 4)
            self.assertEqual(restored['builds'], {k: v for k, v in state['builds'].items() if k != 'z'})

    def test_unsettled_or_misbound_snapshots_cannot_be_reused(self):
        for field, value, message in [('schema', 2, 'incompatible transaction'), ('pending', ['x'], 'inconsistent pending'),
                                      ('tree', 'wrong-tree', 'source tree'),
                                      ('baseline', {'x86_64': ['wrong'], 'aarch64': []}, 'baseline metadata')]:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as temporary:
                before, args = self.snapshot(Path(temporary))
                before[field] = value
                TX.write(args.previous, before)
                with patch.object(TX, 'capture', side_effect=self.capture), \
                     patch.object(TX, 'catalog', return_value=before['catalog']), \
                     patch.object(TX, 'build_inputs', return_value='same'), \
                     patch.object(TX, 'baseline_packages', return_value=[]):
                    with self.assertRaisesRegex(ValueError, message):
                        TX.reuse(args)
                self.assertFalse(args.state.exists())



class WaveReadiness(unittest.TestCase):
    def test_cycle_releases_only_resolvable_members_on_every_architecture(self):
        state = fixture()
        state.update(wave=0, build_release=100)
        for arch in TX.ARCHES:
            state['catalog']['x']['targets'][arch]['build_requires'] = ['y-devel']
        with tempfile.TemporaryDirectory() as temporary:
            args = argparse.Namespace(state=Path(temporary) / 'state.json')
            def resolve(rpmx, recipe, arch, repository, cache, output, release):
                self.assertTrue(repository.startswith('file://'))
                if recipe.parent.name == 'x' and arch == 'aarch64':
                    return {'code': 'RPMX-ROOT-007', 'message': 'missing y-devel'}
                return None
            with patch.object(TX, 'frozen_view', return_value=Path('/snapshot')) as view, patch.object(TX.recipe_inputs, 'resolve', side_effect=resolve):
                self.assertEqual(TX.select_wave(state, args, {'x', 'y', 'z'}), ['y', 'z'])
                view.assert_called_once()
            self.assertEqual(state['blocked']['x']['providers'], ['y'])
            self.assertEqual(set(state['blocked']['x']['targets']), {'aarch64'})
            with patch.object(TX, 'frozen_view', return_value=Path('/snapshot')), patch.object(TX.recipe_inputs, 'resolve', return_value=None):
                self.assertEqual(TX.select_wave(state, args, {'x', 'y', 'z'}), ['x', 'y', 'z'])
                self.assertEqual(state['blocked'], {})

    def test_probes_overlap_but_results_remain_in_plan_order(self):
        barrier = threading.Barrier(2, timeout=5)
        completed = threading.Event()

        def resolve(package, arch):
            barrier.wait()
            if package == 'a':
                self.assertTrue(completed.wait(5))
            else:
                completed.set()
            return {'message': package}

        results = TX.resolve_targets(['b', 'a'], ['x86_64'], resolve, workers=2)
        self.assertEqual(list(results), [('a', 'x86_64'), ('b', 'x86_64')])
        self.assertEqual(results['a', 'x86_64'], {'message': 'a'})
        self.assertEqual(results, TX.resolve_targets(['a', 'b'], ['x86_64'],
                                                   lambda name, arch: {'message': name}, workers=1))

    def test_probe_errors_join_workers_and_reject_invalid_plans(self):
        done = threading.Event()
        barrier = threading.Barrier(2, timeout=5)

        def resolve(name, arch):
            barrier.wait()
            if name == 'a':
                raise RuntimeError('solver crashed')
            done.set()

        with self.assertRaisesRegex(RuntimeError, 'solver crashed'):
            TX.resolve_targets(['a', 'b'], ['x86_64'], resolve, workers=2)
        self.assertTrue(done.is_set())
        for workers in (0, 9):
            with self.assertRaises(ValueError):
                TX.resolve_targets(['a'], ['x86_64'], resolve, workers)
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            TX.resolve_targets(['a', 'a'], ['x86_64'], resolve)

    def test_probe_reports_concurrent_failures_in_package_order(self):
        barrier = threading.Barrier(2, timeout=5)

        def fail(name, arch):
            barrier.wait()
            raise RuntimeError(f'failure in {name}')

        with self.assertRaisesRegex(RuntimeError, 'a/x: failure in a\nb/x: failure in b'):
            TX.resolve_targets(['b', 'a'], ['x'], fail, workers=2)
        for invalid in ('auto', '', '0', '9', '12'):
            with patch.dict(os.environ, ETERNAL_RESOLVE_WORKERS=invalid), self.assertRaisesRegex(
                    ValueError, 'ETERNAL_RESOLVE_WORKERS'):
                TX.resolve_targets(['a'], ['x'], fail)

    def test_decision_requires_exact_evidence_and_is_order_independent(self):
        state = fixture()
        before = copy.deepcopy(state)
        results = {(name, arch): None for name in ('z', 'y', 'x') for arch in reversed(TX.ARCHES)}
        results['y', 'x86_64'] = {'message': 'missing x-devel'}
        ready, blocked = TX.decide_wave(state, ['z', 'y', 'x'], results)
        self.assertEqual(ready, ['x', 'z'])
        self.assertEqual(blocked, {'y': {'providers': ['x'], 'targets': {
            'x86_64': {'message': 'missing x-devel'}}}})
        self.assertEqual(state, before)
        for evidence in ({}, results | {('unrelated', 'x86_64'): None}):
            with self.assertRaisesRegex(ValueError, 'resolution evidence'):
                TX.decide_wave(state, ['x', 'y', 'z'], evidence)

    def test_decision_includes_providers_from_both_architectures(self):
        state = fixture()
        state['catalog']['z']['targets']['aarch64']['build_requires'] = ['x-devel']
        results = {('z', 'x86_64'): None, ('z', 'aarch64'): {'message': 'missing x-devel'}}
        ready, blocked = TX.decide_wave(state, ['z'], results)
        self.assertEqual(ready, [])
        self.assertEqual(blocked['z']['providers'], ['x', 'y'])
        state['arches'] = []
        with self.assertRaisesRegex(ValueError, 'resolution evidence'):
            TX.decide_wave(state, ['z'], {})

    def test_first_wave_resolves_together_and_repairs_follow_dependency_order(self):
        state = fixture()
        state.update(wave=0, build_release=100)
        with tempfile.TemporaryDirectory() as temporary, patch.object(TX, 'frozen_view', return_value=Path('/snapshot')), \
                patch.object(TX.recipe_inputs, 'resolve', return_value=None):
            args = argparse.Namespace(state=Path(temporary) / 'state.json')
            self.assertEqual(TX.select_wave(state, args, {'x', 'y', 'z'}), ['x', 'y', 'z'])
            built(state, 'x', 'new-x')
            built(state, 'y', 'new-y')
            built(state, 'z', 'old-z')
            state['wave'] += 1
            self.assertEqual(TX.select_wave(state, args, set(TX.next_packages(state))), ['y'])

    def test_provenance_repairs_keep_provider_order_even_when_baseline_resolves(self):
        state = fixture()
        state.update(wave=0, build_release=100, requirements=[{'minimum_evr': '1-2'}])
        with tempfile.TemporaryDirectory() as temporary, patch.object(TX, 'frozen_view', return_value=Path('/snapshot')), \
                patch.object(TX.recipe_inputs, 'resolve', return_value=None):
            args = argparse.Namespace(state=Path(temporary) / 'state.json')
            self.assertEqual(TX.select_wave(state, args, {'x', 'y'}), ['x', 'y'])
            state['repairs'] = ['y']
            self.assertEqual(TX.select_wave(state, args, {'x', 'y'}), ['x'])

    def test_missing_seed_fails_instead_of_finishing_an_empty_wave(self):
        state = fixture()
        state.update(wave=0, build_release=100)
        with tempfile.TemporaryDirectory() as temporary:
            args = argparse.Namespace(state=Path(temporary) / 'state.json')
            with patch.object(TX, 'frozen_view', return_value=Path('/snapshot')), patch.object(TX.recipe_inputs, 'resolve', return_value={
                    'code': 'RPMX-ROOT-007', 'message': 'missing seed-devel'}):
                with self.assertRaisesRegex(ValueError, 'compatible seed') as failure:
                    TX.select_wave(state, args, {'x'})
                self.assertIn('seed-devel', str(failure.exception))

    def test_resolution_infrastructure_failures_are_not_deferred(self):
        state = fixture()
        state.update(wave=0, build_release=100)
        with tempfile.TemporaryDirectory() as temporary:
            args = argparse.Namespace(state=Path(temporary) / 'state.json')
            with patch.object(TX, 'frozen_view', return_value=Path('/snapshot')), patch.object(TX.recipe_inputs, 'resolve', side_effect=RuntimeError('metadata unavailable')):
                with self.assertRaisesRegex(RuntimeError, 'metadata unavailable'):
                    TX.select_wave(state, args, {'x'})


if __name__ == '__main__':
    unittest.main()


class OfflineReport(unittest.TestCase):
    def test_explain_and_dry_run_preserve_the_saved_decision(self):
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.json'
            state = fixture()
            state.update(wave=1, pending=['x'], reasons={'x': ['recipe inputs changed'], 'y': ['repair']})
            TX.write(path, state)
            before = path.read_bytes()

            def run(*args):
                return json.loads(subprocess.check_output([sys.executable, ROOT / 'scripts/eternal-build', *args, '--state', path], cwd=tmp))

            plans = run('plan')['packages']
            self.assertEqual(plans, run('dry-run')['packages'])
            self.assertEqual(plans['x']['action'], 'build')
            self.assertEqual(plans['y']['action'], 'defer')
            self.assertIn('x', plans['y']['targets']['x86_64']['waiting_for'])
            self.assertEqual(plans['unrelated']['action'], 'retain')
            self.assertEqual(run('explain', 'y')['packages'], {'y': plans['y']})
            self.assertEqual(path.read_bytes(), before)
            TX.write(path, {'arch': 'x86_64', 'candidates': [], 'ready': [], 'unresolved': {},
                            'missing': {'rpm': ['cmake'], 'dnf5': ['rpm-devel']}, 'available': {'rpm': ['scdoc']}})
            self.assertEqual(run('explain', 'rpm')['packages']['rpm']['available'], ['scdoc'])
            self.assertEqual(run('explain', 'dnf5')['packages']['dnf5']['missing'], ['rpm-devel'])
