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
        for name in ('affected.sh', 'package-hash.sh', 'list-packages.sh'):
            shutil.copy2(ROOT / 'scripts' / name, self.root / 'scripts' / name)
        (self.root / 'scripts/eternal_build/planner').mkdir(parents=True)
        shutil.copy2(ROOT / 'scripts/eternal_build/planner/inputs.py', self.root / 'scripts/eternal_build/planner')
        for name in ('glibc-2.44', 'consumer', 'eternal-release'):
            path = self.root / 'packages' / name / 'package.yaml'
            path.parent.mkdir(parents=True)
            path.write_text(f'name: {name}\n')
        (self.root / 'packages/consumer/package.yaml').write_text(
            'name: consumer\nbuild:\n  sysroot: [glibc-devel]\n'
        )
        (self.root / 'profiles').mkdir()
        (self.root / 'profiles' / 'bootstrap.yaml').write_text('seed: fedora\n')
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
        output = subprocess.check_output([self.root / 'scripts/package-hash.sh', 'glibc-2.44', 'consumer'], cwd=self.root, text=True)
        return dict(line.split() for line in output.splitlines())

    def test_selection_hashes_and_reuse_share_one_policy(self):
        spec = importlib.util.spec_from_file_location('inputs', ROOT / 'scripts/eternal_build/planner/inputs.py')
        policy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(policy)
        all_names = ['consumer', 'eternal-release', 'glibc-2.44']
        for path, selection, invalidated in [
                ('scripts/build-transaction.py', [], []),
                ('scripts/eternal-build', [], []),
                ('scripts/eternal_build/cli.py', [], []),
                ('scripts/eternal_build/worker_cli.py', all_names, all_names),
                ('scripts/bootstrap-waves.py', [], []),
                ('scripts/eternal_build/planner/readiness.py', [], []),
                ('scripts/eternal_build/planner/graph.py', [], []),
                ('scripts/eternal_build/adapters/repository.py', all_names, all_names),
                ('scripts/eternal_build/domain/model.py', [], []),
                ('scripts/transaction-artifacts.py', [], []),
                ('scripts/eternal_build/evidence/fingerprints.py', all_names, all_names),
                ('scripts/planner/unknown.py', all_names, all_names),
                ('scripts/eternal_build/adapters/rpmx.py', all_names, all_names),
                ('profiles/bootstrap.yaml', all_names, all_names),
                ('packages/openssf-compiler-options/files/flags', all_names, all_names),
                ('packages/consumer/files/a b', ['consumer'], ['consumer']),
                ('.rpmx-revision', ['eternal-release'], all_names)]:
            with self.subTest(path=path):
                before = self.hashes()
                file = self.root / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text('new contents\n')
                self.assertEqual(self.selected(), selection)
                after = self.hashes()
                self.assertEqual({n for n in before if before[n] != after[n]}, set(invalidated) & before.keys())
                self.run_git('add', path)
                self.run_git('commit', '-qm', 'change')
                self.assertEqual(self.hashes(), after)
                for name in all_names:
                    self.assertEqual(policy.tree_inputs(self.root, 'HEAD^', name) !=
                                     policy.tree_inputs(self.root, 'HEAD', name), name in invalidated)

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
        self.assertTrue(all(self.hashes()[name] != before[name] for name in before))
        self.run_git('commit', '-qm', 'move')
        moved = self.hashes()
        (self.root / 'packages/glibc-2.44/tool').unlink()
        self.assertNotEqual(moved['glibc-2.44'], self.hashes()['glibc-2.44'])
        self.assertEqual(self.selected(), ['glibc-2.44'])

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

    def test_build_and_unknown_scripts_still_select_every_package(self):
        for name in ('package-artifacts.py', 'new-helper.sh'):
            with self.subTest(name=name):
                script = self.root / 'scripts' / name
                script.touch()
                self.assertEqual(self.selected(), ['consumer', 'eternal-release', 'glibc-2.44'])
                script.unlink()

    def test_profile_change_selects_all_packages(self):
        (self.root / 'profiles/bootstrap.yaml').write_text('changed\n')
        self.assertEqual(self.selected(), ['consumer', 'eternal-release', 'glibc-2.44'])

    def test_builder_change_selects_canary(self):
        (self.root / '.rpmx-revision').write_text('second\n')
        self.assertEqual(self.selected(), ['eternal-release'])

    def test_hash_tracks_direct_recipe_and_shared_inputs(self):
        before = self.hashes()
        (self.root / 'packages/glibc-2.44/package.yaml').write_text('changed\n')
        after_recipe = self.hashes()
        self.assertNotEqual(before['glibc-2.44'], after_recipe['glibc-2.44'])
        self.assertEqual(before['consumer'], after_recipe['consumer'])
        (self.root / 'profiles/bootstrap.yaml').write_text('changed\n')
        after_profile = self.hashes()
        self.assertNotEqual(after_recipe['consumer'], after_profile['consumer'])
        self.assertNotEqual(after_recipe['glibc-2.44'], after_profile['glibc-2.44'])


if __name__ == '__main__':
    unittest.main()
