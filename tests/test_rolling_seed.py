"""A bootstrap tool can enter rolling only once, with its reviewed build roots."""

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.evidence import provenance, seed


class RollingSeed(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.packages = Path(directory.name)
        self.arches = ['x86_64', 'aarch64']
        self.inputs = {arch: 'sha512:' + str(i) * 128 for i, arch in enumerate(self.arches)}
        self.pins = {arch: hashlib.sha256(value.encode()).hexdigest() for arch, value in self.inputs.items()}
        targets = {}
        for arch in self.arches:
            path = self.packages / 'tool' / arch
            path.mkdir(parents=True)
            (path / 'source-manifest.json').write_text(json.dumps(dict(acceptance='passed', installed=['tool'])))
            targets[arch] = dict(consumed=[], rpms=[dict(name='tool', source='tool', file='tool.rpm')])
        self.state = dict(arches=self.arches, builds={'tool': dict(targets=targets)},
                          catalog={'tool': dict(rhel_seed=self.pins)}, baseline={arch: [] for arch in self.arches})

    def verify(self):
        def receipt(path):
            arch = path.parent.name
            return dict(arch=arch, output='tool', roots_complete=True, inputs=[dict(checksum=self.inputs[arch])])
        with patch.object(provenance, 'read', side_effect=receipt):
            return seed.verify_release(self.state, self.packages, 'key', {'tool': self.pins})

    def test_pins_bind_both_architectures(self):
        self.assertEqual(seed.parse_pins(json.dumps(self.pins).encode()), self.pins)
        with self.assertRaisesRegex(ValueError, 'invalid RHEL'):
            seed.parse_pins(json.dumps({'x86_64': self.pins['x86_64']}).encode())
        self.assertEqual(self.verify(), {'tool': self.pins})
        self.inputs['aarch64'] = self.inputs['x86_64']
        with self.assertRaisesRegex(ValueError, 'inputs changed'):
            self.verify()

    def test_seed_cannot_replace_existing_binary_or_source(self):
        for name, source in [('tool', 'other'), ('other', 'tool')]:
            self.state['baseline']['aarch64'] = [dict(name=name, source=source)]
            with self.assertRaisesRegex(ValueError, 'already exists'):
                self.verify()

    def test_requires_acceptance_and_signing(self):
        with self.assertRaisesRegex(ValueError, 'signing key'):
            seed.verify_release(self.state, self.packages, None, {'tool': self.pins})
        (self.packages / 'tool/aarch64/source-manifest.json').write_text('{"acceptance": "not-required"}')
        with self.assertRaisesRegex(ValueError, 'installed seed acceptance'):
            self.verify()

    def test_worker_cannot_change_seed_policy(self):
        with self.assertRaisesRegex(ValueError, 'release tree'):
            seed.verify_release(self.state, self.packages, 'key', {})
        self.state['catalog']['tool'].clear()
        with self.assertRaisesRegex(ValueError, 'release tree'):
            self.verify()
        self.assertEqual(seed.verify_release(self.state, self.packages, None, {}), {})
