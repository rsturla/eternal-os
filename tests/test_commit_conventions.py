"""The commit hook and pull request titles use the same subject rules."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class SubjectRules(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.scripts = self.root / 'scripts'
        self.scripts.mkdir()
        for name in ('check-commits.sh', 'list-packages.sh'):
            shutil.copy(Path(__file__).resolve().parents[1] / 'scripts' / name, self.scripts)
        recipe = self.root / 'packages' / 'new-lib' / 'package.yaml'
        recipe.parent.mkdir(parents=True)
        recipe.touch()

    def check(self, option, value, valid, *args):
        result = subprocess.run([self.scripts / 'check-commits.sh', option, value, *args],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0 if valid else 1, result.stderr)

    def test_subjects_match_for_both_entry_points(self):
        message = self.root / 'message'
        for valid, subjects in (
            (True, ['new-lib: add the library', 'ci: check RPM builds', 'docs: ' + 'a' * 66]),
            (False, ['', 'feat(ci): add a check', 'unknown: add a check', 'ci:  extra space',
                     'ci: Test', 'ci: test.', 'ci: test ', 'ci: test\tfoo', 'ci: #42',
                     'docs: ' + 'a' * 67, 'fixup! ci: add tests']),
        ):
            for subject in subjects:
                with self.subTest(subject=subject):
                    message.write_text(subject + '\n')
                    self.check('--message-file', message, valid)
                    self.check('--title', subject, valid)

    def test_only_commits_allow_a_body(self):
        message = self.root / 'message'
        message.write_text('ci: add tests\n\nExplain why.\n')
        self.check('--message-file', message, True)
        self.check('--title', message.read_text(), False)
        message.write_text('ci: add tests\nMissing blank line.\n')
        self.check('--message-file', message, False)

    def test_title_scope_uses_only_the_packages_changed_since_the_fork(self):
        def git(*args):
            subprocess.run(['git', '-C', self.root, '-c', 'user.name=Test', '-c',
                            'user.email=test@example.org', '-c', 'commit.gpgsign=false',
                            *args], check=True, capture_output=True)

        git('init', '-q', '-b', 'main')
        git('add', '.')
        git('commit', '-qm', 'repo: create fixture')
        git('branch', 'topic')
        other = self.root / 'packages/other'
        other.mkdir()
        (other / 'package.yaml').touch()
        git('add', '.')
        git('commit', '-qm', 'other: add recipe')
        git('switch', 'topic')
        (self.root / 'packages/new-lib/patch').touch()
        git('add', '.')
        git('commit', '-qm', 'new-lib: add patch')
        self.check('--title', 'new-lib: add patch', True, '--base', 'main')
        self.check('--title', 'ci: add patch', False, '--base', 'main')
        self.check('--title', 'ci: add patch', False, '--base', 'missing')
        git('mv', 'packages/new-lib', 'packages/renamed')
        git('commit', '-qm', 'deps: rename package')
        self.check('--title', 'deps: rename package', True, '--base', 'main')
