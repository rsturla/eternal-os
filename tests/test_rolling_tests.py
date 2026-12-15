"""Check published test selection before invoking rpmx."""

import argparse
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'scripts'), *sys.path]):
    from eternal_build.services import rolling_tests


class RollingTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.args = argparse.Namespace(published='https://example.invalid', commit='current',
                                       packages='all', arch='x86_64', output=root / 'out')
        target = dict(has_tests=True, sources=['app'])
        catalog = dict(app=dict(targets={'x86_64': target}))
        self.enterContext(patch.object(rolling_tests.repository, 'read_remote', return_value=dict(commit='current')))
        self.enterContext(patch.object(rolling_tests.generation, 'authenticate'))
        self.enterContext(patch.object(rolling_tests.transaction, 'catalog', return_value=catalog))

    def test_pin_and_selection(self):
        self.args.commit = 'old'
        with self.assertRaisesRegex(ValueError, 'rolling moved'):
            rolling_tests.run(self.args)
        self.args.commit = ''
        for value in ('[]', '"app"', '["missing"]', '["app","app"]'):
            self.args.packages = value
            with self.assertRaisesRegex(ValueError, 'known recipes'):
                rolling_tests.run(self.args)

    def test_reject_mixed_releases(self):
        rpms = [dict(source='app', evr=['0', '1', release]) for release in ['1', '2']]
        with (patch.object(rolling_tests.repository, 'run'),
              patch.object(rolling_tests.repository, 'baseline_packages', return_value=rpms),
              self.assertRaisesRegex(ValueError, 'inconsistent published outputs')):
            rolling_tests.run(self.args)
