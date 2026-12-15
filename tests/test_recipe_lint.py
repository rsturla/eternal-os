"""Exercise the same recipe checks used by local lint and CI."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


class RecipeLint(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.script = self.root / 'scripts/lint-recipes.py'
        self.script.parent.mkdir()
        shutil.copy(Path(__file__).resolve().parents[1] / 'scripts/lint-recipes.py', self.script)
        self.rpmx = self.root / 'fake rpmx'
        self.rpmx.write_text("""#!/bin/sh
case "$2" in */packages/bad/*) sleep 0.1 ;; esac
echo "$1 $3" >&2
case "$2" in */bad/package.yaml) exit 2 ;; esac
""")
        self.rpmx.chmod(0o755)

    def lint(self, *args):
        return subprocess.run([sys.executable, self.script, self.rpmx, *args],
                              text=True, capture_output=True)

    def test_empty_tree_fails(self):
        result = self.lint()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('no recipes', result.stderr)

    def test_missing_executable(self):
        recipe = self.root / 'packages/test/package.yaml'
        recipe.parent.mkdir(parents=True)
        recipe.touch()
        self.rpmx.unlink()
        result = self.lint()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('cannot execute rpmx', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_order_and_errors_across_both_trees(self):
        paths = ['packages/bad', 'packages/good-extra', 'packages/good', 'bootstrap/recipes/bad']
        for directory in reversed(paths):
            path = self.root / directory / 'package.yaml'
            path.parent.mkdir(parents=True)
            path.touch()
        result = self.lint('--strict')
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, ''.join(
            f'==> lint {directory}/package.yaml\nlint --strict\n' for directory in paths))
        for directory in (paths[0], paths[-1]):
            shutil.rmtree(self.root / directory)
        self.assertEqual(self.lint().returncode, 0)
