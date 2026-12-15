from contextlib import chdir
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile

from build import ProjectBuilder


class BehaviorTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd()))
        self.enterContext(chdir(directory))
        source = Path("project").resolve()
        shutil.copytree(Path(__file__).with_name("project"), source)
        self.source = source
        self.builder = ProjectBuilder(str(source), python_executable=sys.executable)

    def test_build_requirements(self):
        assert self.builder.build_system_requires == {"flit_core"}
        assert not self.builder.check_dependencies("wheel")

    def test_prepare_metadata(self):
        metadata_path = self.builder.prepare("wheel", "metadata")
        assert metadata_path and (Path(metadata_path) / "METADATA").is_file()

    def test_wheel(self):
        wheel = Path(self.builder.build("wheel", "dist"))
        with zipfile.ZipFile(wheel) as archive:
            assert archive.read("eternal_fixture.py").find(b"ANSWER = 42") >= 0
            assert (
                "Version: 1.2.3"
                in archive.read("eternal_fixture-1.2.3.dist-info/METADATA").decode()
            )
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "import sys;sys.path.insert(0,sys.argv[1]);import eternal_fixture;assert eternal_fixture.ANSWER==42",
                str(wheel),
            ],
            check=True,
        )

    def test_source_archive(self):
        sdist = Path(self.builder.build("sdist", "dist"))
        with tarfile.open(sdist) as archive:
            assert any(name.endswith("/pyproject.toml") for name in archive.getnames())

    def test_wheel_cli(self):
        # Exercise the installed CLI without creating or populating an isolated env.
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-m",
                "build",
                "--no-isolation",
                "--wheel",
                "--outdir",
                "cli-dist",
                str(self.source),
            ],
            check=True,
        )
        assert list(Path("cli-dist").glob("*.whl"))

    def test_missing_backend(self):
        (self.source / "pyproject.toml").write_text(
            "[build-system]\nrequires = []\nbuild-backend = 'eternal_missing_backend'\n"
        )
        failed = subprocess.run(
            [sys.executable, "-I", "-m", "build", "--no-isolation", "--wheel", str(self.source)],
            capture_output=True,
            text=True,
        )
        assert failed.returncode and "eternal_missing_backend" in failed.stdout + failed.stderr


if __name__ == "__main__":
    unittest.main()
