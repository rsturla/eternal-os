from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class CommitPolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        scripts = self.root / "scripts"
        scripts.mkdir()
        for script in ("check-commits.sh", "list-packages.sh"):
            shutil.copy(Path(__file__).resolve().parents[1] / "scripts" / script, scripts)
        self.git("init", "-q", "-b", "base")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        for name in ("foo", "bar"):
            path = self.root / "packages" / name
            path.mkdir(parents=True)
            (path / "package.yaml").touch()
        self.commit("repo: prepare fixtures")

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "commit.gpgsign=false", "-c",
                                        "core.hooksPath=/dev/null", *args], cwd=self.root, text=True).strip()

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-qm", message)

    def check_head(self, error=None):
        result = subprocess.run(["scripts/check-commits.sh", "--range", "HEAD^..HEAD"],
                                cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, int(bool(error)), result.stderr)
        if error:
            self.assertIn(error, result.stderr)

    def test_many_requires_a_trailer(self):
        for message, error in (("many: reason\n\nMore body", "changes 2 packages"), ("many: reason", None)):
            for name in ("foo", "bar"):
                (self.root / "packages" / name / "package.yaml").write_text(message)
            self.commit("metadata: change both\n\n" + message)
            self.check_head(error)

    def test_merge_with_ordinary_subject(self):
        self.git("switch", "-qc", "topic")
        (self.root / "other").touch()
        self.commit("repo: add file")
        self.git("switch", "-q", "base")
        self.git("merge", "--no-ff", "-qm", "repo: update tree", "topic")
        self.check_head("merge commit")

    def test_area_scope_cannot_hide_a_single_package(self):
        (self.root / "packages/foo/file").touch()
        self.commit("repo: change foo")
        self.check_head("changes packages/foo/")

    def test_tracked_lock(self):
        (self.root / "packages/foo/package.lock.json").touch()
        self.commit("foo: save lock")
        self.check_head("local rpmx lock")
        (self.root / "packages/foo/package.lock.json").unlink()
        self.commit("foo: remove lock")
        self.check_head()
