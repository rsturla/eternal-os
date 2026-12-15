import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from calver.integration import version


def resolve(value):
    distribution = SimpleNamespace(metadata=SimpleNamespace(version=None))
    version(distribution, "use_calver", value)
    return distribution.metadata.version


class BehaviorTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, SOURCE_DATE_EPOCH="0"))
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(directory)

    def test_source_date_epoch(self):
        for epoch, expected in [
            ("0", "1970.01.01"),
            ("86400", "1970.01.02"),
            ("951782400", "2000.02.29"),
        ]:
            os.environ["SOURCE_DATE_EPOCH"] = epoch
            assert resolve(True) == expected

    def test_custom_format(self):
        os.environ["SOURCE_DATE_EPOCH"] = "0"
        assert resolve("%Y.%m") == "1970.01"

    def test_callable(self):
        assert resolve(lambda: "4.2") == "4.2"

    def test_disabled(self):
        assert resolve(False) is None

    def test_existing_metadata(self):
        Path("PKG-INFO").write_text("Metadata-Version: 2.1\nName: fixture\nVersion: 2.3.4\n")
        assert resolve(True) == "2.3.4"

    def test_invalid_epoch(self):
        os.environ["SOURCE_DATE_EPOCH"] = "not-an-epoch"
        try:
            resolve(True)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid SOURCE_DATE_EPOCH accepted")


if __name__ == "__main__":
    unittest.main()
