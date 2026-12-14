import importlib.util
from pathlib import Path
import tempfile
import unittest

import yaml


spec = importlib.util.spec_from_file_location(
    "package_names", Path(__file__).resolve().parents[1] / "scripts/check-package-names.py"
)
names = importlib.util.module_from_spec(spec)
spec.loader.exec_module(names)


class StaticDependencies(unittest.TestCase):
    pin = "libstdc++-16-devel = ${package.version}-${package.release}"

    def check_outputs(self, outputs, directory="packages"):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / directory / "gcc-16/package.yaml"
            path.parent.mkdir(parents=True)
            path.write_text(yaml.safe_dump({
                "package": {"name": "gcc-16"},
                "outputs": outputs,
            }))
            return names.check(root)

    def test_static_can_require_other_packages_alongside_matching_devel(self):
        self.assertEqual(self.check_outputs([
            {"name": "libstdc++-16-static", "dependencies": {"run": ["other-devel", self.pin]}},
            {"name": "libstdc++-16-devel"},
        ]), [])

    def test_matching_devel_must_be_a_sibling(self):
        errors = self.check_outputs([
            {"name": "libstdc++-16-static", "dependencies": {"run": [self.pin]}},
            {"name": "gcc-16-devel"},
        ])
        self.assertIn("libstdc++-16-devel", errors[0])

    def test_each_static_output_needs_its_own_exact_runtime_dependency(self):
        for dependencies in (
            {},
            {"provides": [self.pin]},
            {"run": ["libstdc++-16-devel"]},
            {"run": [self.pin.replace(" = ", " >= ")]},
            {"run": [self.pin.replace("-16", "-15")]},
            {"run": [self.pin.replace("-${package.release}", "")]},
        ):
            with self.subTest(dependencies=dependencies):
                errors = self.check_outputs([
                    {"name": "gcc-16-devel"},
                    {"name": "gcc-16-static", "dependencies": {"run": [
                        "gcc-16-devel = ${package.version}-${package.release}"
                    ]}},
                    {"name": "libstdc++-16-devel"},
                    {"name": "libstdc++-16-static", "dependencies": dependencies},
                ])
                self.assertEqual(len(errors), 1)
                self.assertIn("libstdc++-16-static", errors[0])
                self.assertIn(self.pin, errors[0])

    def test_bootstrap_recipes_are_excluded(self):
        self.assertEqual(self.check_outputs([{"name": "gcc-16-static"}], "bootstrap/recipes"), [])


class PackageNames(unittest.TestCase):
    def fixture(self, output="python-${matrix.python.version}-demo", versions=("3.13", "3.14"), streams=("3.13", "3.14")):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for stream in streams:
            path = root / "packages" / f"python-{stream}" / "package.yaml"
            path.parent.mkdir(parents=True)
            path.write_text(yaml.safe_dump({
                "package": {"name": f"python-{stream}"},
                "outputs": [{"name": f"python-{stream}-default", "dependencies": {"provides": [
                    "python3 = ${package.version}-${package.release}"
                ], "conflicts": [f"python-{other}-default" for other in streams if other != stream]}}],
            }))
        recipe = {
            "package": {"name": "python-demo"},
            "matrix": {"axes": {"python": [{"version": stream} for stream in versions]}},
            "outputs": [{"name": output}],
        }
        path = root / "packages/python-demo/package.yaml"
        path.parent.mkdir()
        path.write_text(yaml.safe_dump(recipe))
        return root

    def test_versioned_modules_and_user_selectors_are_valid(self):
        self.assertEqual(names.check(self.fixture()), [])

    def test_new_stream_has_no_distro_default(self):
        versions = ("3.13", "3.14", "3.15")
        self.assertEqual(names.check(self.fixture(versions=versions, streams=versions)), [])

    def test_every_selector_provides_its_full_version(self):
        root = self.fixture()
        path = root / "packages/python-3.13/package.yaml"
        data = yaml.safe_load(path.read_text())
        data["outputs"][0]["dependencies"]["provides"] = ["python3 = 0"]
        path.write_text(yaml.safe_dump(data))
        self.assertTrue(names.check(root))

    def test_unversioned_module_alias_is_rejected(self):
        root = self.fixture()
        path = root / "packages/python-demo/package.yaml"
        data = yaml.safe_load(path.read_text())
        data["outputs"][0]["dependencies"] = {"provides": ["python-demo = 1-1"]}
        path.write_text(yaml.safe_dump(data))
        self.assertTrue(names.check(root))

    def test_fedora_style_module_identity_is_rejected(self):
        self.assertTrue(names.check(self.fixture(output="python${matrix.python.version}-demo")))

    def test_missing_supported_stream_is_rejected(self):
        self.assertTrue(names.check(self.fixture(versions=("3.14",))))


if __name__ == "__main__":
    unittest.main()
