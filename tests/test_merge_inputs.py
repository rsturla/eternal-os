"""Exercise recipe-level freshness on real, diverging Git histories."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'scripts'), *sys.path]):
    from eternal_build.planner.inputs import check_group, check_overlap


class MergeInputs(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(['git', '-C', self.root, *args], text=True).strip()

    def change(self, path):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(path)
        self.git('add', path)
        self.git('commit', '-qm', path)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.org')
        self.change('packages/a/package.yaml')
        self.git('switch', '-qc', 'topic')
        self.change('packages/a/patch')
        self.git('switch', '-q', 'main')

    def test_independent_recipe_and_docs_allow_exact_group(self):
        self.change('packages/a/README.md')
        self.change('packages/b/package.yaml')
        self.git('switch', '-qc', 'group')
        self.git('merge', '-q', '--no-edit', 'topic')
        check_group(self.root, 'main', 'topic', 'group')
        self.change('extra')
        with self.assertRaisesRegex(ValueError, 'one pull request'):
            check_group(self.root, 'main', 'topic', 'group')

    def test_same_package_needs_rebase_even_when_files_do_not_conflict(self):
        self.change('packages/a/files/README.md')
        with self.assertRaisesRegex(ValueError, 'rebase overlapping recipes: a'):
            check_overlap(self.root, 'main', 'topic')

    def test_rename_keeps_old_owner(self):
        self.git('mv', 'packages/a', 'packages/b')
        self.git('commit', '-qm', 'rename')
        with self.assertRaisesRegex(ValueError, 'overlapping'):
            check_overlap(self.root, 'main', 'topic')
