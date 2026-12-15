import unittest
import platform
import sys
from packaging.version import InvalidVersion, Version
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.requirements import InvalidRequirement, Requirement
from packaging.markers import Marker
from packaging.tags import Tag, sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename


class BehaviorTests(unittest.TestCase):
    def test_version_order(self):
        assert (
            Version("1.0.dev1")
            < Version("1.0a1")
            < Version("1.0rc1")
            < Version("1.0")
            < Version("1.0.post1")
        )
        assert Version("2!1.0") > Version("9.0")
        assert Version("1.0+linux.1") == Version("1.0+LINUX.1")

    def test_specifiers(self):
        constraint = SpecifierSet(">=1.2,!=1.3.*,<2")
        assert "1.2.5" in constraint and "1.3.4" not in constraint and "2.0" not in constraint

    def test_requirements(self):
        requirement = Requirement('demo[fast]>=1.0; python_version >= "3.11"')
        assert requirement.name == "demo" and requirement.extras == {"fast"}
        assert requirement.marker.evaluate({"python_version": "3.14"})
        assert not requirement.marker.evaluate({"python_version": "3.10"})

    def test_markers(self):
        assert Marker('os_name == "posix"').evaluate({"os_name": "posix"})

    def test_canonical_name(self):
        assert canonicalize_name("Eternal_Fixture.Name") == "eternal-fixture-name"

    def test_wheel_filename(self):
        name, version, build, tags = parse_wheel_filename(
            "eternal_fixture-1.0-py3-none-any.whl"
        )
        assert name == "eternal-fixture" and version == Version("1.0") and not build
        assert Tag("py3", "none", "any") in tags

    def test_system_tags(self):
        system_tags = list(sys_tags())
        assert any(
            tag.interpreter == f"cp{sys.version_info.major}{sys.version_info.minor}"
            for tag in system_tags
        )
        assert Tag("py3", "none", "any") in system_tags
        assert any(
            tag.platform.endswith("_" + platform.machine().lower()) for tag in system_tags
        )

    def test_invalid_inputs(self):
        for function, value, exception in [
            (Version, "not version", InvalidVersion),
            (SpecifierSet, ">=broken", InvalidSpecifier),
            (Requirement, "@@@", InvalidRequirement),
        ]:
            try:
                function(value)
            except exception:
                pass
            else:
                raise AssertionError((function, value))


if __name__ == "__main__":
    unittest.main()
