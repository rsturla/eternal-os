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
                text = path.read_text()
                self.assertIn('file://', text)
                self.assertNotIn('remote', text)
                self.assertEqual('- patch' in text, recipe.parent.name == 'gzip')
                self.assertEqual(built, {})

            with (patch.object(waves, 'freeze', return_value={'seed'}),
                  patch.object(waves, 'provides', return_value={'gcc'}),
                  patch.object(waves.transaction.recipe_inputs, 'resolve_profile', side_effect=resolve),
                  patch.object(waves.subprocess, 'run'),
                  patch.object(waves.ladder, 'verify', side_effect=[({'gzip.rpm': 'abc'}, set()),
                                                                    ValueError('bad receipt')])):
                with self.assertRaisesRegex(ValueError, 'bad receipt'):
                    waves.wave('x86_64', root / 'wave', profile, targets, set(targets),
                               built, ['seed'], root / 'cache', False)
            self.assertEqual(built, {})
            decision = json.loads((root / 'wave/wave.json').read_text())
            self.assertEqual(decision['ready'], ['gzip', 'scdoc'])
