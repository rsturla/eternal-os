from contextlib import chdir
from pathlib import Path
import base64
import csv
import hashlib
import os
import runpy
import subprocess
import sys
import tempfile
import unittest

from installer import install
from installer.destinations import SchemeDictionaryDestination
from installer.sources import WheelFile
from installer.utils import parse_entrypoints

make_wheel = runpy.run_path(str(Path(__file__).with_name("wheel_fixture.py")))["wheel"]


def install_fixture():
    archive = make_wheel("wheels")
    prefix = Path("prefix").resolve()
    scheme = {
        "purelib": str(prefix / "lib"),
        "platlib": str(prefix / "lib"),
        "headers": str(prefix / "include"),
        "scripts": str(prefix / "bin"),
        "data": str(prefix),
    }
    destination = SchemeDictionaryDestination(
        scheme,
        interpreter=sys.executable,
        script_kind="posix",
        bytecode_optimization_levels=[0],
    )
    with WheelFile.open(archive) as source:
        source.validate_record(validate_contents=True)
        install(source, destination, additional_metadata={"INSTALLER": b"eternal-test\n"})
    return prefix


class BehaviorTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd()))
        self.enterContext(chdir(directory))

    def test_install_module(self):
        prefix = install_fixture()
        assert (prefix / "lib/eternal_fixture/__init__.py").is_file()
        assert list((prefix / "lib/eternal_fixture/__pycache__").glob("*.pyc"))
        assert (
            prefix / "lib/eternal_fixture-1.0.dist-info/INSTALLER"
        ).read_text() == "eternal-test\n"
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "import sys;sys.path.insert(0,sys.argv[1]);import eternal_fixture;assert eternal_fixture.ANSWER==42",
                str(prefix / "lib"),
            ],
            check=True,
        )

    def test_console_script(self):
        prefix = install_fixture()
        script = prefix / "bin/eternal-fixture"
        assert script.is_file() and os.access(script, os.X_OK)
        assert script.read_text().splitlines()[0] == "#!" + sys.executable
        # Execute the installed script itself so its shebang and selected interpreter
        # matter. Only this temporary installation supplies its fixture module.
        launched = subprocess.run(
            [str(script)],
            env={**os.environ, "PYTHONPATH": str(prefix / "lib")},
            check=True,
            capture_output=True,
            text=True,
        )
        assert launched.stdout == "fixture-cli-ok\n"

    def test_record_hashes(self):
        prefix = install_fixture()
        records = list(
            csv.reader(
                (prefix / "lib/eternal_fixture-1.0.dist-info/RECORD").read_text().splitlines()
            )
        )
        assert records and any(row[0].endswith("eternal-fixture") for row in records)
        for relative, digest, size in records:
            path = prefix / "lib" / relative
            if digest:
                data = path.read_bytes()
                actual = (
                    base64.urlsafe_b64encode(hashlib.sha256(data).digest())
                    .rstrip(b"=")
                    .decode()
                )
                assert digest == "sha256=" + actual and int(size) == len(data), relative

    def test_parse_entrypoints(self):
        assert list(
            parse_entrypoints("[console_scripts]\nprobe = eternal_fixture.cli:main\n")
        ) == [("probe", "eternal_fixture.cli", "main", "console")]

    def test_corrupt_wheel(self):
        archive = make_wheel("wheels")
        # Reject a wheel whose payload has changed since RECORD was written.
        import zipfile

        Path("corrupted").mkdir()
        bad = Path("corrupted") / archive.name
        with zipfile.ZipFile(archive) as source, zipfile.ZipFile(bad, "w") as target:
            for name in source.namelist():
                target.writestr(
                    name, b"corrupt" if name.endswith("__init__.py") else source.read(name)
                )
        try:
            with WheelFile.open(bad) as source:
                source.validate_record(validate_contents=True)
        except ValueError as error:
            assert "__init__.py" in str(error), error
        else:
            raise AssertionError("corrupted wheel accepted")


if __name__ == "__main__":
    unittest.main()
