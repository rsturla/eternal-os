"""Check the RHEL bootstrap trust boundary without subscription access."""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import sys
import unittest
from unittest.mock import patch

import yaml


ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.services import ladder as bootstrap


class Rebootstrap(unittest.TestCase):
    def test_snapshot_requires_exact_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            seed = Path(tmp)
            rpm = seed / 'example.rpm'
            rpm.write_bytes(b'original')
            checksum = hashlib.sha512(b'original').hexdigest()
            (seed / 'SHA512SUMS').write_text(f'{checksum}  ./example.rpm\n')
            self.assertEqual(bootstrap.seed_inventory(seed), {'example.rpm': 'sha512:' + checksum})
            extra = seed / 'extra.rpm'
            extra.write_bytes(b'extra')
            with self.assertRaises(ValueError):
                bootstrap.seed_inventory(seed)
            extra.unlink()
            rpm.write_bytes(b'changed')
            with self.assertRaises(ValueError):
                bootstrap.seed_inventory(seed)
            rpm.unlink()
            with self.assertRaises(ValueError):
                bootstrap.seed_inventory(seed)

    def test_require_known_inputs_in_every_root(self):
        allowed = {'sha512:seed', 'sha512:parent'}
        records = [{'name': 'make', 'checksum': value} for value in allowed]
        bootstrap.check_inputs(records, allowed)
        with self.assertRaises(ValueError):
            bootstrap.check_inputs([], allowed)
        with self.assertRaisesRegex(ValueError, 'unknown input make'):
            bootstrap.check_inputs(records + [{'name': 'make', 'checksum': 'sha512:other'}], allowed)

    def test_verify_checks_source_test_and_binary_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            directory = output / 'x86_64'
            (directory / 'source').mkdir(parents=True)
            binary = directory / 'make.rpm'
            binary.write_bytes(b'out')
            source = directory / 'source/source-root.lock.json'
            test = directory / 'test.lock.yaml'
            report = {'outcome': 'passed', 'artifacts': {'rpms': [str(binary)]},
                      'environments': [{'lock': str(test)}]}
            (output / 'run-report.json').write_text(json.dumps(report))
            record = {'name': 'gcc', 'checksum': 'sha512:known'}
            expected = json.dumps({'packages': {'x86_64': [record]}})
            receipt = {'schema': 1, 'roots_complete': True, 'inputs': [record]}
            allowed = {'sha512:known'}
            source.write_text(expected)
            test.write_text(expected)
            with patch.object(bootstrap.subprocess, 'check_output', return_value=json.dumps(receipt)):
                self.assertEqual(bootstrap.verify(output, 'x86_64', allowed),
                                 ({'make.rpm': bootstrap.digest(binary)}, allowed))
                for lock in (source, test):
                    lock.write_text(expected.replace('known', 'foreign'))
                    with self.assertRaisesRegex(ValueError, 'unknown input gcc'):
                        bootstrap.verify(output, 'x86_64', allowed)
                    lock.write_text(expected)
            for change in ({'roots_complete': False}, {'inputs': []},
                           {'inputs': [dict(record, checksum='sha512:foreign')]}):
                with patch.object(bootstrap.subprocess, 'check_output', return_value=json.dumps(receipt | change)):
                    with self.assertRaises(ValueError):
                        bootstrap.verify(output, 'x86_64', allowed)

    @unittest.skipUnless(shutil.which(bootstrap.RPMX), 'requires rpmx')
    def test_native_seed_inventory(self):
        if subprocess.run([bootstrap.RPMX, 'inputs', '--help'], capture_output=True).returncode:
            self.skipTest('requires the pinned rpmx with native input support')
        for arch in ('x86_64', 'aarch64'):
            with self.subTest(arch=arch):
                packages = bootstrap.seed_packages(bootstrap.bootstrap_plan(arch))
                self.assertEqual(len(packages), len(set(packages)))
                self.assertTrue({'make', 'diffutils', 'gmp-devel', 'golang-bin'} <= set(packages))
                self.assertFalse({'patch', 'golang-1.26', 'gengen', 'gnulib', 'help2man', 'gengetopt'} & set(packages))

    @patch.object(bootstrap.subprocess, 'check_output')
    def test_capture_sees_only_declared_parents(self, rpmx):
        def cell(packages, outputs):
            return json.dumps({'plan': {
                'source_assembly': {'steps': [{'needs_packages': ['assemble'], 'needs_sysroot': ['sdk']}]},
                'cells': [{
                    'package': 'source-only', 'version': '2', 'release': '1',
                    'packages': packages, 'sysroot': ['new-devel >= 1'],
                    'pipeline': [{'needs_packages': ['generator'], 'needs_sysroot': ['headers']}],
                    'build_tests': [
                        {'packages': ['check'], 'skip': None, 'optional': False, 'pipeline': [
                            {'needs_packages': ['check-tool'], 'needs_sysroot': ['target-only']},
                            {'needs_packages': [], 'needs_sysroot': [], 'needs': ['fallback']}]},
                        {'packages': ['unused'], 'optional': True},
                        {'packages': ['skipped'], 'optional': False, 'skip': 'not supported'}],
                    'outputs': outputs,
                }]}})

        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / 'profile.yaml'
            profile.write_text('packages: {install: [shell]}')
            recipe = Path(tmp) / 'recipe.yaml'
            recipe.write_text('package: {epoch: 1}')
            stage = dict(profile=str(profile), arch='aarch64', extra_tools=['tool'], fixed_point=[],
                         extra_sysroot=[], inputs=[], recipes=[recipe], seed=False, replaces={})
            consumer = dict(stage, name='consumer', inputs=['parent'])
            plan = {'stages': [dict(stage, name='parent'), consumer]}
            rpmx.return_value = cell(['self'], [{'name': 'self', 'provides': []}])
            self.assertIn('self', bootstrap.seed_packages(plan))
            parent = cell([], [{'name': 'lib', 'provides': ['api = 3']}])
            child = cell(['lib', 'api', 'new-tool', 'source-only'], [])
            rpmx.side_effect = [parent, child, parent, child, parent, child]
            expected = ['shell', 'tool', 'assemble', 'sdk', 'new-devel', 'generator', 'headers',
                        'check', 'check-tool', 'fallback']
            self.assertEqual(bootstrap.seed_packages(plan), expected + ['new-tool', 'source-only'])
            consumer['inputs'] = []
            self.assertEqual(bootstrap.seed_packages(plan), expected + ['lib', 'api', 'new-tool', 'source-only'])
            consumer['replaces'] = {'replacement': ['lib']}
            with self.assertRaisesRegex(ValueError, 'unavailable seed'):
                bootstrap.seed_packages(plan)

            consumer['seed'] = True
            rpmx.side_effect = [parent, child]
            self.assertIn('lib', bootstrap.seed_packages(plan))

    def test_parent_must_satisfy_the_requested_version(self):
        try:
            __import__('rpm')
        except ImportError:
            self.skipTest('requires python3-rpm')
        offers = {'lib = 1:2-1', 'api = 1', 'unversioned'}
        self.assertTrue(bootstrap.provided('lib >= 1:2', offers))
        self.assertFalse(bootstrap.provided('lib > 1:2-1', offers))
        self.assertFalse(bootstrap.provided('api >= 2', offers))
        self.assertFalse(bootstrap.provided('unversioned = 1', offers))

    def test_seed_has_no_external_repositories(self):
        ladder = yaml.safe_load((bootstrap.BASE / 'bootstrap.yaml').read_text())
        for stage in ladder['stages']:
            profile = yaml.safe_load((bootstrap.BASE / stage['profile']).read_text())
            self.assertEqual(profile['repositories'], [
                {'id': 'rhel', 'baseurl': 'file://../.work/rhel/$basearch'}])
            self.assertEqual(profile['builder']['image'], ladder['seed']['image'])
            self.assertEqual(profile['releasever'], ladder['seed']['releasever'])
            self.assertFalse(profile['options']['weak_deps'])

    def test_only_seed_the_compiler_that_production_uses(self):
        ladder = yaml.safe_load((bootstrap.BASE / 'bootstrap.yaml').read_text())
        stages = {stage['name']: stage for stage in ladder['stages']}
        seed, = stages['go-seed']['packages']
        self.assertIn('go-seed', stages['go-selfhost']['inputs'])
        self.assertEqual(stages['go-selfhost']['replaces'][seed], 'golang-bin')
        for path in stages['go-selfhost']['recipes']:
            recipe = yaml.safe_load((bootstrap.BASE / path).read_text())
            self.assertIn(seed, recipe['build']['packages'])
            self.assertNotIn('golang-bin', recipe['build']['packages'])

    @patch.object(bootstrap, 'go_minimum', return_value='1.24.6')
    @patch.object(bootstrap.subprocess, 'check_output', return_value='1.24.5')
    def test_go_bootstrap_minimum_includes_patch_version(self, rpm, minimum):
        plan = {'stages': [
            {'name': 'seed', 'inputs': [], 'replaces': {}, 'recipes': [
                bootstrap.BASE / 'recipes/golang-1.26/package.yaml']},
            {'name': 'next', 'inputs': ['seed'], 'replaces': {'golang-1.26': ['golang-bin']}, 'recipes': [
                ROOT / 'packages/golang-1.27/package.yaml']},
        ]}
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp)
            (snapshot / 'golang-bin-1.24.6-1.x86_64.rpm').touch()
            with self.assertRaisesRegex(ValueError, 'intermediate compiler'):
                bootstrap.check_go_chain(plan, snapshot, snapshot / 'cache')
            rpm.return_value = '1.24.6'
            seed, production = bootstrap.check_go_chain(plan, snapshot, snapshot / 'cache')
            self.assertEqual(seed['target'], production['version'])
            self.assertEqual(seed['compiler'], 'golang-bin')
            self.assertEqual(production['compiler'], 'golang-1.26')
            with patch.dict(plan['stages'][1], inputs=[]):
                with self.assertRaisesRegex(ValueError, 'cannot identify bootstrap compiler'):
                    bootstrap.check_go_chain(plan, snapshot, snapshot / 'cache')
            minimum.side_effect = ['1.24.6', '1.28.1']
            with self.assertRaisesRegex(ValueError, '1.28.1'):
                bootstrap.check_go_chain(plan, snapshot, snapshot / 'cache')

    def test_each_bootstrap_variant_has_a_consumer(self):
        variants = {p.parent.name for p in (bootstrap.BASE / 'recipes').glob('*/package.yaml')}
        selected = set()
        for manifest in ('bootstrap.yaml', 'fedora.yaml'):
            ladder = yaml.safe_load((bootstrap.BASE / manifest).read_text())
            for stage in ladder['stages']:
                if 'recipes' not in stage:
                    selected.update(stage['packages'])
        self.assertEqual(variants, selected)

    def test_rhel_builds_each_recipe_once(self):
        ladder = yaml.safe_load((bootstrap.BASE / 'bootstrap.yaml').read_text())
        seen = set()
        for stage in ladder['stages']:
            recipes = stage.get('recipes') or [
                f'recipes/{name}/package.yaml' for name in stage['packages']]
            for recipe in recipes:
                path = (bootstrap.BASE / recipe).resolve()
                self.assertTrue(path.is_file(), recipe)
                self.assertNotIn(path, seen)
                seen.add(path)

    def test_registration_client_locks(self):
        for arch in ('x86_64', 'aarch64'):
            lock = bootstrap.BASE / 'seeds' / f'client-{arch}.sha256'
            names = set()
            lines = lock.read_text().splitlines()
            for role, prefix in (('# layout', 'filesystem-'),
                                 ('# release /etc/pki/rpm-gpg/RPM-GPG-KEY-redhat-release', 'redhat-release-')):
                self.assertEqual(lines.count(role), 1)
                self.assertTrue(Path(lines[lines.index(role) + 1].split()[1]).name.startswith(prefix))
            for line in lines:
                if line.startswith('#'):
                    continue
                self.assertRegex(line, rf'^[0-9a-f]{{64}}  (baseos|appstream|codeready-builder)'
                                       rf'/os/Packages/\w/[\w.+-]+\.(noarch|{arch})\.rpm$')
                name = Path(line.split()[1]).name
                self.assertNotIn(name, names)
                names.add(name)
            self.assertTrue(any(name.startswith('subscription-manager-1.') for name in names))
