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
                surfaces={'empty': {}, 'four': {'openssl4-devel': {'provides': ['openssl4-devel', 'openssl-devel']}}},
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
