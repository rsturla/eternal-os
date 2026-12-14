"""Check the RHEL bootstrap trust boundary without subscription access."""

import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('rebootstrap', ROOT / 'scripts/rebootstrap.py')
bootstrap = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bootstrap)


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
            {'name': 'seed', 'inputs': [], 'recipes': [
                bootstrap.BASE / 'recipes/golang-1.26/package.yaml']},
            {'name': 'next', 'inputs': ['seed'], 'recipes': [
                ROOT / 'packages/golang-1.27/package.yaml']},
        ]}
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp)
            (snapshot / 'golang-bin-test.rpm').touch()
            with self.assertRaisesRegex(ValueError, 'intermediate compiler'):
                bootstrap.check_go_chain(plan, snapshot, snapshot / 'cache')
            rpm.return_value = '1.24.6'
            seed, production = bootstrap.check_go_chain(plan, snapshot, snapshot / 'cache')
            self.assertEqual(seed['target'], production['version'])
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
            for line in lock.read_text().splitlines():
                self.assertRegex(line, rf'^[0-9a-f]{{64}}  (baseos|appstream|codeready-builder)'
                                       rf'/os/Packages/\w/[\w.+-]+\.(noarch|{arch})\.rpm$')
                name = Path(line.split()[1]).name
                self.assertNotIn(name, names)
                names.add(name)
            self.assertTrue(any(name.startswith('subscription-manager-1.') for name in names))
