import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from setuptools_scm import get_version


class VersionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("SETUPTOOLS_SCM_", "VCS_VERSIONING_", "GIT_"))
        }
        self.environment = patch.dict(os.environ, environment, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def infer(self, **overrides):
        configuration = dict(
            root=str(self.root),
            fallback_root=str(self.root),
            local_scheme="no-local-version",
        )
        configuration.update(overrides)
        return get_version(dist_name="fixture-package", **configuration)

    def test_explicit_fallback_without_vcs(self):
        self.assertEqual(self.infer(fallback_version="4.5.6"), "4.5.6")

    def test_missing_vcs_and_fallback_is_an_error(self):
        with self.assertRaises(LookupError):
            self.infer()

    def test_distribution_specific_override(self):
        with patch.dict(
            os.environ, {"SETUPTOOLS_SCM_PRETEND_VERSION_FOR_FIXTURE_PACKAGE": "9.8.7"}
        ):
            self.assertEqual(self.infer(), "9.8.7")


if __name__ == "__main__":
    unittest.main()
