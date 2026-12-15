"""Reject an image that differs from the solver or pinned candidate."""

from argparse import Namespace
from hashlib import sha256
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.services import base_image
    from eternal_build.evidence import base
    from eternal_build.adapters.storage import write


class BaseImage(unittest.TestCase):
    def setUp(self):
        self.installed = ['eternal-base-rolling-1.x86_64', 'bash-5-1.x86_64', 'filesystem-1-1.noarch']
        self.transaction = {'rpms': [
            dict(nevra=name, action='Install', reason='Dependency' if i else 'User',
                 repo_id='@stored_transaction(eternal)') for i, name in enumerate(self.installed)]}

    def test_exact_closure_in_any_order(self):
        base.check_inventory(self.transaction, self.installed[::-1], 'x86_64')

    def test_missing_duplicate_and_leaked_packages(self):
        for inventory in (self.installed[:-1], self.installed + self.installed,
                          self.installed + ['gcc-16-1.x86_64']):
            with self.assertRaisesRegex(ValueError, 'inventory'):
                base.check_inventory(self.transaction, inventory, 'x86_64')

    def test_only_base_and_its_native_dependencies(self):
        for change in (dict(action='Remove'), dict(reason='User'), dict(repo_id='other'),
                       dict(reason='Weak Dependency'), dict(nevra='bash-5-1.aarch64')):
            transaction = deepcopy(self.transaction)
            transaction['rpms'][1].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                base.check_inventory(transaction, [rpm['nevra'] for rpm in transaction['rpms']], 'x86_64')

    def test_stale_index_is_rejected_before_running_podman(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'repodata').mkdir()
            (root / 'repodata/repomd.xml').write_bytes(b'another generation')
            with patch.object(base_image.subprocess, 'run') as run, patch.object(base_image.platform, 'machine', return_value='x86_64'):
                with self.assertRaisesRegex(ValueError, 'pinned generation'):
                    base_image.check(Namespace(repository=root, index_sha256='a' * 64))
                run.assert_not_called()

    def test_staging_matrix_rejects_replay_mixed_snapshots_and_changed_logs(self):
        commit, run, baseline = '1' * 40, '23', 'a' * 64
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for arch in ('x86_64', 'aarch64'):
                directory = root / f'base-{arch}'
                directory.mkdir()
                log = arch.encode()
                (directory / 'install.log').write_bytes(log)
                transaction = deepcopy(self.transaction)
                for rpm in transaction['rpms']:
                    rpm['nevra'] = rpm['nevra'].replace('x86_64', arch)
                record = {'schema': 'base-install/v1', 'arch': arch, 'baseline': baseline,
                          'candidate': base.staging_id(commit, run, baseline), 'requested': ['eternal-base'],
                          'index': 'b' * 64, 'key': 'c' * 64, 'runner': 'd' * 64,
                          'transaction': transaction, 'installed': [p['nevra'] for p in transaction['rpms']],
                          'log': sha256(log).hexdigest()}
                write(directory / 'base.json', record)
            self.assertEqual(set(base.combine(root, commit, run)['targets']), {'x86_64', 'aarch64'})
            with self.assertRaisesRegex(ValueError, 'mixed'):
                base.combine(root, commit, '24')
            with self.assertRaisesRegex(ValueError, 'mixed'):
                base.combine(root, '2' * 40, run)
            other = 'e' * 64
            write(directory / 'base.json', dict(record, baseline=other, candidate=base.staging_id(commit, run, other)))
            with self.assertRaisesRegex(ValueError, 'mixed'):
                base.combine(root, commit, run)
            write(directory / 'base.json', record)
            (directory / 'install.log').write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'mixed'):
                base.combine(root, commit, run)
