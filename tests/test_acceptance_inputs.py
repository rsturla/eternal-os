"""Exercise the same selection on a cyclic runtime and a separate test tool."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'scripts'), *sys.path]):
    from eternal_build.planner import acceptance


class AcceptanceInputs(unittest.TestCase):
    def setUp(self):
        self.rpms = [dict(name=name, source=name, sha256=name, provides=[name], requires=requires)
                     for name, requires in [('app', ['lib']), ('lib', ['app']), ('tool', []), ('other', [])]]
        self.installed = {'app', 'lib', 'tool'}

    def test_unknown_or_unbuilt_subject_is_rejected_before_transfer(self):
        state = dict(builds={'missing-recipe': {}}, catalog={'unbuilt': {}})
        for selection in (['missing-recipe'], ['unbuilt'], [], 'unbuilt', [None]):
            with self.assertRaisesRegex(ValueError, 'built recipes'):
                acceptance.candidates(state, 'x86_64', selection)

    def test_cycle_and_test_tool_transfer_omit_unrelated_builds(self):
        builds = {r['name']: dict(targets={'x86_64': dict(rpms=[r])}) for r in self.rpms}
        catalog = dict(app=dict(targets={'x86_64': dict(test_packages=['tool'])}))
        state = dict(baseline={'x86_64': []}, builds=builds, catalog=catalog)
        self.assertEqual(acceptance.candidates(state, 'x86_64', ['app']), ['app', 'lib', 'tool'])

    def test_file_dependency_and_rich_dependency_fallback(self):
        self.rpms[0]['requires'] = ['/usr/bin/helper']
        self.rpms[2]['payload'] = [['/usr/bin/helper', 'digest']]
        builds = {r['name']: dict(targets={'x86_64': dict(rpms=[r])}) for r in self.rpms}
        catalog = dict(app=dict(targets={'x86_64': dict(test_packages=[])}))
        state = dict(baseline={'x86_64': []}, builds=builds, catalog=catalog)
        self.assertEqual(acceptance.candidates(state, 'x86_64', ['app']), ['app', 'tool'])
        self.rpms[3]['exclusions'] = ['app']
        self.assertEqual(acceptance.candidates(state, 'x86_64', ['app']), ['app', 'other', 'tool'])
        self.rpms[0]['requires'] = ['lib >= 2']
        self.assertEqual(acceptance.candidates(state, 'x86_64', ['app']), sorted(builds))
        self.rpms[0]['requires'] = ['(tool or lib)']
        self.assertEqual(acceptance.candidates(state, 'x86_64', ['app']), sorted(builds))

    def test_changed_runtime_or_test_input_and_alternate_provider(self):
        before = acceptance.fingerprint(self.rpms, self.installed)
        for rpm in self.rpms:
            rpm['sha256'] = 'changed'
            self.assertEqual(acceptance.fingerprint(self.rpms, self.installed) == before, rpm['name'] == 'other')
            rpm['sha256'] = rpm['name']
        self.rpms[-1]['exclusions'] = ['lib']
        self.assertNotEqual(acceptance.fingerprint(self.rpms, self.installed), before)
        self.rpms[-1]['exclusions'] = []
        self.rpms[-1]['provides'].append('lib')
        self.assertNotEqual(acceptance.fingerprint(self.rpms, self.installed), before)

    def test_only_installed_packages_from_verified_environment_locks(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        lock = directory / 'root.lock.yaml'
        lock.write_text(json.dumps(dict(document='rpmx-root-lock', version=2, archs=['x86_64'],
                                        root_digest='root', packages=dict(noarch=[dict(name='tool')]))))
        report = dict(inputs=[dict(name='other')], environments=[
            dict(status='passed', lock=str(lock), root_digest='root')])
        (directory / 'results.json').write_text(json.dumps(report))
        self.assertEqual(acceptance.installed(directory, 'x86_64'), (['tool'], ['root']))
        with self.assertRaisesRegex(ValueError, 'lock differs'):
            acceptance.installed(directory, 'aarch64')
        report['environments'].clear()
        (directory / 'results.json').write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, 'incomplete acceptance'):
            acceptance.installed(directory, 'x86_64')
