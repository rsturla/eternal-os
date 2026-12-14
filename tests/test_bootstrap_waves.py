"""Exercise bootstrap readiness without a network, credentials or RPM builds."""

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('waves', ROOT / 'scripts/bootstrap-waves.py')
waves = importlib.util.module_from_spec(SPEC)
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    SPEC.loader.exec_module(waves)


class BootstrapWaves(unittest.TestCase):
    def test_bootstrap_variant_is_an_input_but_not_a_completed_production_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            arch = 'x86_64'
            run = base / '.work/rhel-build' / arch
            stages = []
            inventory = {'seed': {}, 'stages': {}}
            for name, recipes in [('make', 'bootstrap/recipes'), ('patch', 'packages')]:
                repo = base / name
                output = run / name / name / arch
                repo.mkdir()
                output.mkdir(parents=True)
                for directory in (repo, output):
                    (directory / f'{name}.rpm').write_bytes(b'fixture')
                stages.append({'name': name, 'order': [name], 'repo': name, 'replaces': {},
                               'recipes': [str(ROOT / recipes / name / 'package.yaml')]})
                inventory['stages'][name] = waves.ladder.inventory(repo)
            (run / 'plan.json').write_text(json.dumps({'stages': stages}))
            (run / 'inventory.json').write_text(json.dumps(inventory))
            (base / 'profiles').mkdir()
            (base / 'profiles/rhel.profile.yaml').write_text('packages: {install: []}')
            catalog = {name: {'targets': {arch: {'build_requires': []}}} for name in ('make', 'patch')}
            with (patch.object(waves.ladder, 'BASE', base),
                  patch.object(waves.ladder, 'seed_inventory', return_value={}),
                  patch.object(waves.platform, 'machine', return_value=arch),
                  patch.object(waves.transaction, 'catalog', return_value=catalog),
                  patch.object(sys, 'argv', ['bootstrap-waves.py', '--plan-only']),
                  patch.object(waves, 'wave', return_value={'make'}) as wave):
                waves.main()
            self.assertEqual(wave.call_args.args[4], {'make'})
            self.assertEqual(set(wave.call_args.args[5]), {'make', 'patch'})

    def test_rpm_waits_for_its_tools_and_dnf_waits_for_rpm(self):
        targets = {'rpm': {'build_requires': ['scdoc', 'cmake', 'gcc-c++']},
                   'dnf5': {'build_requires': ['rpm-devel']},
                   'scdoc': {'build_requires': ['gcc']}}
        available = {'gcc'}
        ready, blocked = waves.candidates(targets, set(targets), available)
        self.assertEqual(ready, ['scdoc'])
        self.assertEqual(blocked['dnf5'], ['rpm-devel'])
        available.add('scdoc')
        ready, blocked = waves.candidates(targets, {'rpm', 'dnf5'}, available)
        self.assertEqual(ready, [])
        self.assertEqual(blocked['rpm'], ['cmake', 'gcc-c++'])
        available.update(['cmake', 'gcc-c++'])
        self.assertEqual(waves.candidates(targets, {'rpm', 'dnf5'}, available)[0], ['rpm'])

    def test_only_expose_a_complete_wave(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            targets = {name: {'build_requires': []} for name in ('gzip', 'scdoc')}
            profile = {'packages': {'install': ['gcc']}, 'repositories': [{'id': 'remote'}]}
            built = {}

            def resolve(rpmx, recipe, arch, path, cache, evidence):
                (evidence / 'inputs').mkdir()
                (evidence / 'inputs' / f'{arch}.json').write_text(json.dumps({
                    'target': arch, 'inputs': {'root': {'packages': {'build': [{'checksum': 'seed'}]}}}}))
                text = path.read_text()
                self.assertIn('file://', text)
                self.assertNotIn('remote', text)
                self.assertEqual('- patch' in text, recipe.parent.name == 'gzip')
                self.assertEqual(built, {})

            def verify(output, arch, allowed, check_receipt):
                # Both versions are in the snapshot. Only one is in the planned lock.
                checksum = 'seed' if output.name == 'gzip' else 'stale'
                check_receipt(output, {'roots_complete': True, 'inputs': [{'root': 'build', 'checksum': checksum}]})
                return {'gzip.rpm': 'abc'}, set()

            with (patch.object(waves, 'freeze', return_value={'seed', 'stale'}),
                  patch.object(waves, 'provides', return_value={'gcc'}),
                  patch.object(waves.transaction.recipe_inputs, 'resolve_profile', side_effect=resolve),
                  patch.object(waves.subprocess, 'run'),
                  patch.object(waves.ladder, 'verify', side_effect=verify)):
                with self.assertRaisesRegex(ValueError, 'differ from locked build inputs'):
                    waves.wave('x86_64', root / 'wave', profile, targets, set(targets),
                               built, ['seed'], root / 'cache', False)
            self.assertEqual(built, {})
            decision = json.loads((root / 'wave/wave.json').read_text())
            self.assertEqual(decision['ready'], ['gzip', 'scdoc'])


class EmptyBaseline(unittest.TestCase):
    def test_standard_entry_point_drops_seed_before_native_pass(self):
        spec = importlib.util.spec_from_file_location('driver', ROOT / 'scripts/build-waves.py')
        driver = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(driver)
        arch = 'x86_64'
        catalog = {'consumer': {'targets': {arch: {'build_requires': []}}}}
        phases = []

        def run(target, directory, profile, targets, waiting, built, seed, cache, plan_only):
            phases.append((directory.name, list(seed), set(waiting)))
            return set(waiting)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / 'profiles').mkdir()
            (base / 'profiles/rhel.profile.yaml').write_text('packages: {install: []}')
            with (patch.object(waves.ladder, 'BASE', base),
                  patch.object(waves.platform, 'machine', return_value=arch),
                  patch.object(waves, 'initial_outputs', return_value=({}, ['seed'], set())),
                  patch.object(waves.transaction, 'catalog', return_value=catalog),
                  patch.object(driver, 'load', return_value=waves) as load,
                  patch.object(sys, 'argv', ['build-waves.py', '--empty-baseline']),
                  patch.object(waves, 'wave', side_effect=run)):
                driver.main()
                load.assert_called_once_with('bootstrap-waves')
        self.assertEqual(phases, [('initial-0', ['seed'], {'consumer'}), ('native-0', [], {'consumer'})])
