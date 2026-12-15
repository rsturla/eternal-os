"""Exercise package selection and cache keys against a small git checkout."""

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class BuildSelectionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'scripts').mkdir()
        for name in ('affected.sh', 'package-hash.sh', 'list-packages.sh', 'lint-all.sh', 'lint-recipes.py'):
            shutil.copy2(ROOT / 'scripts' / name, self.root / 'scripts' / name)
        (self.root / 'scripts/eternal_build/planner').mkdir(parents=True)
        shutil.copy2(ROOT / 'scripts/eternal_build/planner/inputs.py', self.root / 'scripts/eternal_build/planner')
        for name in ('glibc-2.44', 'consumer', 'eternal-release', 'openssf-compiler-options'):
            path = self.root / 'packages' / name / 'package.yaml'
            path.parent.mkdir(parents=True)
            path.write_text(f'name: {name}\n')
        (self.root / 'packages/consumer/package.yaml').write_text(
            'name: consumer\nbuild:\n  sysroot: [glibc-devel]\n'
        )
        (self.root / 'profiles').mkdir()
        (self.root / 'profiles' / 'bootstrap.yaml').write_text('seed: fedora\n')
        (self.root / '.rpmx-canary').write_text('eternal-release\n')
        (self.root / '.rpmx-revision').write_text('first\n')
        (self.root / 'rpmx-defaults.yaml').write_text('schema: 1\n')
        self.run_git('init', '-q')
        self.run_git('config', 'user.email', 'test@example.test')
        self.run_git('config', 'user.name', 'Test')
        self.run_git('add', '.')
        self.run_git('commit', '-qm', 'initial')

    def run_git(self, *args):
        return subprocess.run(['git', *args], cwd=self.root, check=True, capture_output=True, text=True)

    def selected(self):
        output = subprocess.check_output([self.root / 'scripts/affected.sh', '--base', 'HEAD', '--json'], cwd=self.root, text=True)
        return json.loads(output)

    def hashes(self):
        output = subprocess.check_output([self.root / 'scripts/package-hash.sh'], cwd=self.root, text=True)
        return dict(line.split() for line in output.splitlines())

    def policy(self):
        path = self.root / 'scripts/eternal_build/planner/inputs.py'
        spec = importlib.util.spec_from_file_location('inputs', path)
        policy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(policy)
        return policy

    def test_lint_scope_only_narrows_known_inputs(self):
        policy = self.policy()
        for paths, expected in [
                (None, 'full'), (set(), 'full'),
                ({'README.md', 'docs/git-workflow.md', 'packages/consumer/README.md'}, 'docs'),
                ({'packages/consumer/files/README.md', 'README.md'}, 'recipes'),
                ({'packages/consumer/package.yaml'}, 'recipes'),
                ({'packages/missing/package.yaml'}, 'full'),
                ({'packages/consumer/package.yaml', '.rpmx-revision'}, 'full'),
                ({'tests/test_recipe_policy.py'}, 'full'),
                ({'bootstrap/recipes/demo/package.yaml'}, 'full'),
                ({'.github/workflows/ci.yml'}, 'full')]:
            with self.subTest(paths=paths):
                self.assertEqual(policy.lint_scope(paths), expected)

    def test_docs_lint_needs_no_rpm_tools(self):
        (self.root / 'README.md').touch()
        result = subprocess.run([self.root / 'scripts/lint-all.sh', '--base', 'HEAD', '--strict'],
                                check=True, capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), 'Lint scope: docs')

    def test_recipe_lint_uses_the_same_changed_files_as_selection(self):
        script = self.root / 'scripts/lint-recipes.py'
        (self.root / 'packages/consumer/patch').touch()
        self.run_git('add', '.')
        self.run_git('commit', '-qm', 'consumer: change patch')
        result = subprocess.run([script, 'echo', '--base', 'HEAD^', '--strict'],
                                check=True, capture_output=True, text=True)
        self.assertEqual(result.stdout.splitlines(), ['==> lint packages/consumer/package.yaml',
                         f'lint {self.root}/packages/consumer/package.yaml --strict'])

    def test_selection_hashes_and_reuse_share_one_policy(self):
        policy = self.policy()
        all_names = sorted(self.hashes())
        for path, selection, invalidated in [
                ('scripts/eternal-build', [], []),
                ('scripts/eternal_build/worker_cli.py', [], []),
                ('scripts/eternal_build/adapters/repository.py', [], []),
                ('scripts/planner/unknown.py', [], []),
                ('profiles/bootstrap.yaml', [], []),
                ('rpmx-defaults.yaml', [], []),
                ('packages/openssf-compiler-options/files/flags', ['openssf-compiler-options'], ['openssf-compiler-options']),
                ('packages/consumer/README.md', [], []),
                ('packages/consumer/files/README.md', ['consumer'], ['consumer']),
                ('packages/consumer/tests/check.sh', ['consumer'], ['consumer']),
                ('packages/consumer/patches/fix.patch', ['consumer'], ['consumer']),
                ('packages/consumer/files/a b', ['consumer'], ['consumer']),
                ('.rpmx-revision', ['eternal-release'], [])]:
            with self.subTest(path=path):
                before = self.hashes()
                file = self.root / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text('new contents\n')
                self.assertEqual(self.selected(), selection)
                after = self.hashes()
                self.assertEqual({n for n in before if before[n] != after[n]}, set(invalidated))
                self.run_git('add', path)
                self.run_git('commit', '-qm', 'change')
                self.assertEqual(self.hashes(), after)
                for name in all_names:
                    self.assertEqual(policy.tree_inputs(self.root, 'HEAD^', name) !=
                                     policy.tree_inputs(self.root, 'HEAD', name), name in invalidated)

    def test_checkpoint_changes_are_independent_of_recipe_selection(self):
        policy = self.policy()
        for path in ['profiles/bootstrap.yaml', 'scripts/package-hash.sh', '.rpmx-revision',
                     'rpmx-defaults.yaml', 'scripts/eternal_build/evidence/elf.py',
                     'scripts/eternal_build/planner/checkpoint.py',
                     'scripts/eternal_build/evidence/fingerprints.py',
                     'scripts/eternal_build/evidence/provenance.py',
                     'scripts/eternal_build/adapters/filtering.py', 'scripts/eternal_build/planner/impact.py']:
            with self.subTest(path=path):
                file = self.root / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text('changed')
                self.run_git('add', path)
                self.assertEqual(self.selected(), ['eternal-release'] if path == '.rpmx-revision' else [])
                diff = self.run_git('diff', '--name-only', 'HEAD', '--', *policy.CHECKPOINT_INPUTS)
                self.assertEqual(diff.stdout.strip(), path)
                self.run_git('commit', '-qm', 'change')

    def test_selection_and_publication_edits_preserve_checkpoint(self):
        policy = self.policy()
        for path in ('scripts/eternal_build/planner/inputs.py', '.rpmx-canary',
                     'scripts/eternal_build/evidence/generation.py',
                     'scripts/eternal_build/services/publication.py', '.github/workflows/ci.yml'):
            file = self.root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            with file.open('a') as stream:
                stream.write('# independent edit\n')
            self.run_git('add', path)
        self.assertEqual(self.run_git('diff', '--name-only', 'HEAD', '--', *policy.CHECKPOINT_INPUTS).stdout, '')

    def test_move_mode_and_deletion_invalidate_the_owning_recipes(self):
        source = self.root / 'packages/consumer/tool'
        source.write_text('tool')
        self.run_git('add', '.')
        self.run_git('commit', '-qm', 'tool')
        before = self.hashes()
        source.chmod(0o755)
        self.assertNotEqual(self.hashes()['consumer'], before['consumer'])
        self.run_git('mv', 'packages/consumer/tool', 'packages/glibc-2.44/tool')
        self.assertEqual(self.selected(), ['consumer', 'glibc-2.44'])
        after = self.hashes()
        self.assertEqual({n for n in before if before[n] != after[n]}, {'consumer', 'glibc-2.44'})
        self.run_git('commit', '-qm', 'move')
        moved = self.hashes()
        (self.root / 'packages/glibc-2.44/tool').unlink()
        self.assertNotEqual(moved['glibc-2.44'], self.hashes()['glibc-2.44'])
        self.assertEqual(self.selected(), ['glibc-2.44'])

    def test_recipe_deletion_and_rename_cannot_silently_retain_published_rpms(self):
        for operation in [('rm', 'packages/consumer/package.yaml'),
                          ('mv', 'packages/consumer', 'packages/replacement')]:
            with self.subTest(operation=operation):
                self.run_git(*operation)
                result = subprocess.run([self.root / 'scripts/affected.sh', '--base', 'HEAD', '--json'],
                                        cwd=self.root, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('deleting or renaming recipes: consumer', result.stderr)
                self.assertEqual(result.stdout, '')
                self.run_git('reset', '--hard', 'HEAD')

    def test_recipe_change_selects_only_its_source(self):
        (self.root / 'packages/glibc-2.44/package.yaml').write_text('changed\n')
        self.assertEqual(self.selected(), ['glibc-2.44'])

    def test_publication_changes_preserve_recipe_selection(self):
        for name in ('transaction-artifacts.py', 'publish-repo.sh', 'publish-bucket.sh'):
            with self.subTest(name=name):
                script = self.root / 'scripts' / name
                script.write_text('changed\n')
                self.assertEqual(self.selected(), [])
                script.unlink()
        (self.root / 'scripts/transaction-artifacts.py').touch()
        (self.root / 'packages/consumer/package.yaml').write_text('changed\n')
        self.assertEqual(self.selected(), ['consumer'])

    def test_configured_canary_only_applies_to_builder_only_changes(self):
        config = self.root / '.rpmx-canary'
        config.write_text('consumer\n')
        self.assertEqual(self.selected(), [])
        (self.root / '.rpmx-revision').write_text('second\n')
        self.assertEqual(self.selected(), ['consumer'])
        config.write_text('unknown\n')
        with self.assertRaisesRegex(SystemExit, 'canary package'):
            self.policy().selected(['consumer'], 'HEAD')
        (self.root / 'packages/glibc-2.44/patch').touch()
        self.assertEqual(self.selected(), ['glibc-2.44'])

    def test_builder_change_selects_canary(self):
        (self.root / '.rpmx-revision').write_text('second\n')
        self.assertEqual(self.selected(), ['eternal-release'])

if __name__ == '__main__':
    unittest.main()
