"""Reject an image that differs from the solver or pinned candidate."""

from argparse import Namespace
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.services import base_image


class BaseImage(unittest.TestCase):
    def setUp(self):
        self.installed = ['eternal-base-rolling-1.x86_64', 'bash-5-1.x86_64', 'filesystem-1-1.noarch']
        self.transaction = {'rpms': [
            dict(nevra=name, action='Install', reason='Dependency' if i else 'User',
                 repo_id='@stored_transaction(eternal)') for i, name in enumerate(self.installed)]}

    def test_exact_closure_in_any_order(self):
        base_image.check_inventory(self.transaction, self.installed[::-1], 'x86_64')

    def test_missing_duplicate_and_leaked_packages(self):
        for inventory in (self.installed[:-1], self.installed + self.installed,
                          self.installed + ['gcc-16-1.x86_64']):
            with self.assertRaisesRegex(ValueError, 'inventory'):
                base_image.check_inventory(self.transaction, inventory, 'x86_64')

    def test_only_base_and_its_native_dependencies(self):
        for change in (dict(action='Remove'), dict(reason='User'), dict(repo_id='other'),
                       dict(reason='Weak Dependency'), dict(nevra='bash-5-1.aarch64')):
            transaction = deepcopy(self.transaction)
            transaction['rpms'][1].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                base_image.check_inventory(transaction, [rpm['nevra'] for rpm in transaction['rpms']], 'x86_64')

    def test_stale_index_is_rejected_before_running_podman(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'repodata').mkdir()
            (root / 'repodata/repomd.xml').write_bytes(b'another generation')
            with patch.object(base_image.subprocess, 'run') as run, patch.object(base_image.platform, 'machine', return_value='x86_64'):
                with self.assertRaisesRegex(ValueError, 'pinned generation'):
                    base_image.check(Namespace(repository=root, index_sha256='a' * 64))
                run.assert_not_called()
