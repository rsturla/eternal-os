"""Keep publisher credentials out of candidate discovery and tool installation."""

from pathlib import Path
import unittest

import yaml


class ReleasePermissions(unittest.TestCase):
    def test_secrets_are_scoped_to_consumers(self):
        workflow = Path(__file__).resolve().parents[1] / '.github/workflows/release.yml'
        release = yaml.safe_load(workflow.read_text())
        steps = release['jobs']['repository'].pop('steps')
        self.assertNotIn('secrets.', str(release))
        grants = {
            'Write keys': {'PRIVATE_KEY': 'RPMX_SIGNING_KEY', 'PUBLIC_KEY': 'RPMX_PUBLIC_KEY'},
            'Publish repository': {'AWS_ACCESS_KEY_ID': 'PACKAGES_S3_ACCESS_KEY_ID',
                                   'AWS_SECRET_ACCESS_KEY': 'PACKAGES_S3_SECRET_ACCESS_KEY'},
        }
        for step in steps:
            for variable, secret in grants.pop(step['name'], {}).items():
                self.assertEqual(step['env'].pop(variable), '${{ secrets.' + secret + ' }}')
            self.assertNotIn('secrets.', str(step))
        self.assertFalse(grants)
        self.assertEqual(steps[-1]['name'], 'Remove signing keys')
        self.assertEqual(steps[-1]['if'], 'always()')
