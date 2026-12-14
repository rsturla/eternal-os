"""Provider selection must follow the resolver, including when a stream stays available."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'scripts'), *sys.path]):
    from eternal_build.planner.providers import Choice, choices
    from eternal_build.services import transaction as tx


def fixture():
    catalog = {}
    baseline = {}
    builds = {'openssl4': {'wave': 0, 'targets': {}, 'view': {}}}
    published = {'consumed': {}, 'locked': {}}
    for arch in tx.ARCHES:
        for name in ('openssl3', 'openssl4', 'generic', 'pinned', 'indirect'):
            binary = name + '-devel' if name.startswith('openssl') else name
            provides = [binary, 'openssl-devel'] if binary != name else [name]
            requires = {'generic': ['openssl-devel'], 'pinned': ['openssl3-devel']}.get(name, [])
            target = dict(sources=[name], outputs=[dict(name=binary, provides=provides)],
                          build_requires=requires, requires=[], candidate_repository={'exclude': []})
            catalog.setdefault(name, {'targets': {}})['targets'][arch] = target
            if name in ('generic', 'pinned', 'indirect'):
                published['consumed'].setdefault(name, {})[arch] = ['openssl3']
                published['locked'].setdefault(name, {})[arch] = {'openssl3': ['openssl3-devel']}
        baseline[arch] = [dict(source='openssl3', name='openssl3-devel', requires=[],
                               provides=['openssl3-devel', 'openssl-devel'])]
        builds['openssl4']['targets'][arch] = dict(consumed=[], requires=[], locked={}, rpms=[
            dict(source='openssl4', name='openssl4-devel', provides=['openssl4-devel', 'openssl-devel'])])
    return dict(catalog=catalog, baseline=baseline, arches=list(tx.ARCHES), policy={}, published=published,
                interfaces={'openssl4': dict.fromkeys(tx.ARCHES, 'four')}, builds=builds,
                baseline_interfaces={'openssl4': dict.fromkeys(tx.ARCHES, 'empty')},
                surfaces={'empty': {}, 'four': {'openssl4-devel': {'contract': 'v4', 'provides': ['openssl4-devel', 'openssl-devel']}}},
                commit='test', wave=1, reasons={}, build_release=1)


class ProviderSelection(unittest.TestCase):
    def setUp(self):
        self.state = fixture()
        self.arch = 'x86_64'

    def candidates(self, name='generic'):
        return choices(tx.DependencyIndex(self.state, self.arch), name)

    def test_only_direct_generic_requirements_follow_a_competing_stream(self):
        choice, = self.candidates()
        self.assertEqual(choice, Choice('openssl-devel', {'openssl3-devel'}, {'openssl3-devel', 'openssl4-devel'}))
        self.assertIsNone(choice.reason({'openssl3-devel', 'unrelated'}, self.arch))
        self.assertEqual(choice.reason({'openssl4-devel'}, self.arch),
                         'openssl-devel provider changed from openssl3-devel to openssl4-devel on x86_64')
        with self.assertRaisesRegex(ValueError, 'no resolved'):
            choice.reason(set(), self.arch)
        for name in ('pinned', 'indirect'):
            self.assertEqual(self.candidates(name), [])

    def test_new_runtime_alternative_does_not_migrate_pinned_builds(self):
        for arch in tx.ARCHES:
            self.state['baseline'][arch].append(dict(
                source='pinned', name='pinned', requires=['openssl-libs'], provides=['pinned']))
            self.state['builds']['openssl4']['targets'][arch]['rpms'].append(dict(
                source='openssl4', name='openssl4-libs', provides=['openssl-libs']))
        self.state['surfaces']['four']['openssl4-libs'] = {'provides': ['openssl-libs']}
        self.assertEqual(tx.next_packages(self.state), {})
        self.assertEqual(self.candidates('pinned'), [])
        self.state['policy']['openssl4'] = ['pinned']
        self.assertIn('pinned', tx.next_packages(self.state))

    def test_recheck_version_changes_but_skip_tool_payload_churn(self):
        self.state['baseline_interfaces']['openssl4'][self.arch] = 'previous'
        record = self.state['surfaces']['four']['openssl4-devel']
        old = dict(record, tools='old')
        self.state['surfaces']['previous'] = {'openssl4-devel': old}
        self.assertEqual(self.candidates(), [])
        old['contract'] = 'v3'
        self.assertEqual(len(self.candidates()), 1)

    def test_exclusions_and_empty_and_missing_locks(self):
        target = self.state['catalog']['generic']['targets'][self.arch]
        target['candidate_repository']['exclude'] = ['openssl4*']
        self.assertEqual(self.candidates(), [])
        target['candidate_repository']['exclude'] = []
        history = self.state['published']
        history['locked']['generic'][self.arch] = {}
        history['consumed']['generic'][self.arch] = []
        self.assertEqual(self.candidates(), [])
        del history['locked']['generic'][self.arch]
        self.assertEqual(self.candidates(), [])
        self.assertIn('generic', tx.next_packages(self.state))

    def test_rebuilt_consumer_tracks_its_own_view_and_reversion(self):
        self.state['builds']['generic'] = dict(view={'openssl4': {self.arch: 'four'}}, targets={
            self.arch: dict(rpms=[], consumed=['openssl4'], locked={'openssl4': ['openssl4-devel']})})
        self.assertEqual(self.candidates(), [])
        self.state['interfaces']['openssl4'][self.arch] = 'empty'
        choice, = self.candidates()
        self.assertEqual(choice.previous, {'openssl4-devel'})
        self.assertEqual(choice.available, {'openssl3-devel'})


class ProviderDispatch(unittest.TestCase):
    def setUp(self):
        import tempfile
        from types import SimpleNamespace
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.args = SimpleNamespace(state=Path(directory.name) / 'state.json')
        self.state = fixture()
        self.selected = dict.fromkeys(tx.ARCHES, 'openssl3-devel')
        self.view = self.enterContext(patch.object(tx, 'frozen_view', return_value=Path('/snapshot')))
        self.resolve = self.enterContext(patch.object(tx.recipe_inputs, 'resolve', side_effect=self.probe))

    def probe(self, tool, recipe, arch, snapshot, cache, output, release):
        import json
        self.assertEqual(snapshot, 'file:///snapshot')
        self.assertEqual(recipe.parent.name, 'generic')
        if self.selected[arch] is None:
            return {'message': 'conflict'}
        package = dict(name=self.selected[arch], origin={'repository': 'eternal'})
        seed = dict(name='openssl3-devel', origin={'repository': 'seed'})
        record = dict(document='rpmx-build-inputs', version=1, recipe='sha512:' + 'a' * 128, target=arch,
                      inputs=dict(root={'packages': {arch: [package, seed]}}))
        (output / 'inputs').mkdir(parents=True)
        (output / 'inputs' / f'{arch}.json').write_text(json.dumps(record))

    def test_change_on_one_target_schedules_both_without_duplicate_probes(self):
        self.selected['aarch64'] = 'openssl4-devel'
        self.assertEqual(tx.next_packages(self.state), {})
        self.assertEqual(tx.select_wave(self.state, self.args, set()), ['generic'])
        self.assertEqual(self.state['reasons'], {'generic': [
            'openssl-devel provider changed from openssl3-devel to openssl4-devel on aarch64']})
        self.assertEqual(self.resolve.call_count, 2)
        self.assertEqual(self.state['snapshot'], 'snapshot')

    def test_unchanged_solver_choice_settles_without_dispatch(self):
        self.assertEqual(tx.select_wave(self.state, self.args, set()), [])
        self.assertEqual(self.state['reasons'], {})
        self.assertNotIn('snapshot', self.state)
        self.assertFalse((self.args.state.parent / 'readiness/wave-1/generic').exists())
        self.assertEqual(self.resolve.call_count, 2)

    def test_unsatisfied_requirement_cannot_silently_settle(self):
        self.selected['aarch64'] = None
        with self.assertRaisesRegex(ValueError, 'no buildable package'):
            tx.select_wave(self.state, self.args, set())
        self.assertIn('aarch64', self.state['blocked']['generic']['targets'])

    def test_reject_invalid_lock_versions_and_bundle_digests(self):
        import json
        output = self.args.state.parent / 'inputs'
        output.mkdir()
        path = output / 'x86_64.json'
        record = dict(document='rpmx-build-inputs', version=1, recipe='sha512:' + 'a' * 128,
                      target='x86_64', inputs={'root': {'packages': {}}})
        for change in ({'version': True}, {'version': 1.0}, {'recipe': True},
                       {'recipe': 'generic'}, {'recipe': 'sha512:' + 'g' * 128}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'invalid input record'):
                path.write_text(json.dumps(record | change))
                tx.recipe_inputs.resolved_binaries(output.parent, 'x86_64')

    def test_malformed_resolution_stops_planning(self):
        def invalid(*args):
            self.probe(*args)
            arch, output = args[2], args[5]
            (output / 'inputs' / f'{arch}.json').write_text('{"inputs":{}}')

        self.resolve.side_effect = invalid
        with self.assertRaisesRegex(ValueError, 'invalid input record'):
            tx.select_wave(self.state, self.args, set())
        self.assertEqual(self.state['reasons'], {})

    def test_solver_failure_stops_planning(self):
        self.resolve.side_effect = OSError('offline')
        with self.assertRaisesRegex(RuntimeError, 'offline'):
            tx.select_wave(self.state, self.args, set())
        self.assertEqual(self.state['reasons'], {})
