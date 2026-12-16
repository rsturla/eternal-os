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
    from eternal_build.domain.requests import Release
    from eternal_build.evidence import provenance, seed
    from eternal_build.services import publication


class RollingSeed(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.packages = Path(directory.name) / 'packages'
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

    def receipt(self, path):
        arch = path.parent.name
        return dict(arch=arch, output='tool', roots_complete=True, inputs=[dict(checksum=self.inputs[arch])])

    def verify(self):
        with patch.object(provenance, 'read', side_effect=self.receipt):
            return seed.verify_release(self.state, self.packages, {'tool': self.pins})

    def test_seed_cannot_downgrade_signed_rolling(self):
        candidate = self.packages.parent
        args = Release(candidate=candidate, source_sha='a' * 40, base_url='https://example.invalid',
                       output=candidate / 'out', incremental=True)
        prior = dict(signature='signed', evidence={})
        with (patch.object(publication, 'verify_candidate', return_value=self.state),
              patch.object(seed, 'release_pins', return_value={'tool': self.pins}),
              patch.object(provenance, 'read', side_effect=self.receipt),
              patch.object(publication.repo, 'read_remote', return_value=prior),
              self.assertRaisesRegex(ValueError, 'signed baseline requires a signing key')):
            publication.prepare_release(args)
        self.assertFalse(args.output.exists())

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

    def test_requires_acceptance(self):
        (self.packages / 'tool/aarch64/source-manifest.json').write_text('{"acceptance": "not-required"}')
        with self.assertRaisesRegex(ValueError, 'installed seed acceptance'):
            self.verify()

    def test_worker_cannot_change_seed_policy(self):
        with self.assertRaisesRegex(ValueError, 'release tree'):
            seed.verify_release(self.state, self.packages, {})
        self.state['catalog']['tool'].clear()
        with self.assertRaisesRegex(ValueError, 'release tree'):
            self.verify()
        self.assertEqual(seed.verify_release(self.state, self.packages, {}), {})
