from contextlib import chdir
from pathlib import Path
import shutil
import tempfile
import unittest
import zipfile
import os
from unittest.mock import patch

from hatch_vcs.version_source import VCSVersionSource
from hatchling import build


class VersionTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd()))
        source = Path(root) / "project"
        shutil.copytree(Path(__file__).with_name("project"), source)
        self.enterContext(chdir(source))
        self.dist = source / "dist"
        self.dist.mkdir()

    def test_fallback(self):
        source = VCSVersionSource(str(Path.cwd()), {"fallback-version": "1.2.3"})
        self.assertEqual(source.get_version_data()["version"], "1.2.3")

    def test_wheel_version(self):
        with patch.dict(os.environ, SETUPTOOLS_SCM_PRETEND_VERSION="1.2.3"):
            wheel = self.dist / build.build_wheel(str(self.dist))
        with zipfile.ZipFile(wheel) as archive:
            assert b"Version: 1.2.3" in archive.read("eternal_fixture-1.2.3.dist-info/METADATA")
            generated = archive.read("eternal_fixture/_version.py").decode()
            namespace = {}
            exec(compile(generated, "_version.py", "exec"), namespace)
            assert namespace["__version__"] == "1.2.3"

    def test_missing_metadata(self):
        source = VCSVersionSource(str(Path.cwd()), {})
        with self.assertRaises(LookupError):
            source.get_version_data()


if __name__ == "__main__":
    unittest.main()
