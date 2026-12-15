"""Distribution policy beyond rpmx schema and payload validation."""
from fnmatch import fnmatchcase
from pathlib import Path
import re
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]


def recipes(directory):
    return {p.parent.name: yaml.safe_load(p.read_text())
            for p in (ROOT / directory).glob("*/package.yaml")}


def provides(recipe):
    return {o["name"]: sorted(o.get("dependencies", {}).get("provides", []))
            for o in recipe["outputs"]}


class RecipePolicy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.production = recipes("packages")
        cls.bootstrap = recipes("bootstrap/recipes")

    def test_bootstrap_contract(self):
        ladder = yaml.safe_load((ROOT / "bootstrap/bootstrap.yaml").read_text())
        for stage in ladder["stages"]:
            for name in stage.get("packages", []):
                self.assertIn(name, self.bootstrap, stage["name"])
            for recipe in stage.get("recipes", []):
                self.assertTrue((ROOT / "bootstrap" / recipe).is_file(), recipe)
        for name, seed in self.bootstrap.items():
            with self.subTest(package=name):
                self.assertEqual(seed["package"]["name"], name)
                self.assertIn(name, self.production)
                rolling = self.production[name]
                if name == "gengetopt":
                    # Only the executable is needed to regenerate the parser.
                    self.assertEqual(provides(seed), {name: provides(rolling)[name]})
                else:
                    self.assertEqual(provides(seed), provides(rolling))
                if name.startswith("golang-"):
                    self.assertEqual(seed["package"]["version"], rolling["package"]["version"])
                    self.assertEqual(seed["sources"], rolling["sources"])
                    self.assertEqual(seed["patches"], rolling["patches"])
                    for patch in seed["patches"]:
                        relative = Path(name) / patch["file"]
                        self.assertEqual((ROOT / "bootstrap/recipes" / relative).read_bytes(),
                                         (ROOT / "packages" / relative).read_bytes())

    def test_sources_and_defaults(self):
        for directory, recipes_by_name in (("packages", self.production), ("bootstrap/recipes", self.bootstrap)):
            for name, recipe in recipes_by_name.items():
                with self.subTest(directory=directory, package=name):
                    self.assertNotIn("maintainers", recipe["package"])
                    for section in (recipe, recipe["build"]):
                        self.assertFalse({"seed", "stages", "stage", "replaces"} & section.keys())
                    for source in recipe.get("sources", []):
                        self.assertRegex(source["digest"], r"^sha512:[0-9a-f]{128}$")
                        self.assertTrue(source["locators"])
                        for locator in source["locators"]:
                            self.assertTrue(locator["url"].startswith("https://"), locator)
                            if source["kind"] == "git":
                                self.assertRegex(locator["commit"], r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
                    package = ROOT / directory / name
                    for patch in recipe.get("patches", []):
                        path = (package / patch["file"]).resolve()
                        self.assertTrue(path.is_relative_to(package.resolve()) and path.is_file(), path)

    def test_output_licenses(self):
        for package, recipe in self.production.items():
            for index, output in enumerate(recipe["outputs"]):
                name = output["name"]
                with self.subTest(package=package, output=name):
                    files = output["files"]
                    self.assertTrue(files["license"])
                    for path in files["license"]:
                        self.assertTrue(path.startswith(f"/usr/share/licenses/{name}/"), path)
                        self.assertNotIn("..", Path(path).parts)
                        if index:
                            self.assertTrue(any(fnmatchcase(path, glob) for glob in files["include"]), path)

    def test_production_splits(self):
        for package, recipe in self.production.items():
            libs = package + "-libs"
            siblings = provides(recipe)
            for index, output in enumerate(recipe["outputs"]):
                name = output["name"]
                with self.subTest(package=package, output=name):
                    if index:
                        self.assertFalse(name.endswith(("-dev", "-common")))
                    elif not output.get("metapackage"):
                        self.assertTrue(output.get("tests") or recipe.get("tests"))
                    includes = output["files"].get("include", [])
                    if not index:
                        self.assertNotIn("/**", includes)
                    if not name.endswith("-static"):
                        self.assertNotIn("@static", includes)
                    if "static-archive" in output.get("lint", {}).get("allow", []):
                        # Clang selects compiler-rt archives even for dynamically linked executables.
                        llvm = re.fullmatch(r"llvm-(\d+)", package)
                        if llvm and name == f"compiler-rt-{llvm[1]}":
                            self.assertIn(f"/usr/lib/{package}/lib/clang/{llvm[1]}/lib/**", includes)
                        else:
                            self.assertRegex(name, r"^(binutils-devel|gcc-\d+|glibc-\d+\.\d+-devel)$")
                    deps = output.get("dependencies", {})
                    run = deps.get("run", [])
                    self.assertNotIn("filesystem", run)
                    if libs in siblings and name in (package, package + "-devel"):
                        self.assertIn(libs + " = ${package.version}-${package.release}", run)
                    for dep in run + deps.get("provides", []):
                        self.assertFalse(dep.startswith("pkgconfig("), dep)
                    for dep in run:
                        pin = re.fullmatch(r"([^\s<>=!]+)\s*=\s*[^\s=]+-[^\s=]+", dep)
                        if pin:
                            self.assertIn(pin[1], siblings, dep)

    def test_language_selectors_are_optional_and_mutually_exclusive(self):
        selectors = {}
        for package, recipe in self.production.items():
            for output in recipe["outputs"]:
                if output["name"] == package + "-default":
                    selectors[output["name"]] = output["dependencies"]
        for name, deps in selectors.items():
            package = name.removesuffix("-default")
            family = package.rsplit("-", 1)[0]
            with self.subTest(selector=name):
                self.assertIn(package + " = ${package.version}-${package.release}", deps["run"])
                for other in selectors.keys() - {name}:
                    if other.rsplit("-", 2)[0] == family:
                        self.assertIn(other, deps.get("conflicts", []))
                for output in self.production[package]["outputs"]:
                    for dep in output.get("dependencies", {}).get("run", []):
                        self.assertNotIn(dep.split()[0], selectors, output["name"])

    def test_compiler_policy(self):
        native = yaml.safe_load((ROOT / "profiles/native.profile.yaml").read_text())
        self.assertIn("openssf-compiler-options", native["packages"]["install"])
        defaults = yaml.safe_load((ROOT / "rpmx-defaults.yaml").read_text())
        environment = defaults["build"]["environment"]
        for key, template in {
            "RPM_PACKAGE_NAME": "${package.name}",
            "RPM_PACKAGE_VERSION": "${package.version}",
            "RPM_PACKAGE_RELEASE": "${package.release}",
            "RPM_ARCH": "${arch}",
        }.items():
            self.assertEqual(environment[key], template)
        path = environment["PATH"].split(":")
        self.assertLess(path.index("/usr/libexec/eternal/gcc/bin"), path.index("/usr/bin"))
        for profile in (ROOT / "profiles").glob("*.profile.yaml"):
            self.assertNotIn("flags", yaml.safe_load(profile.read_text()), profile)
        for name, recipe in self.production.items():
            env = recipe["build"].get("environment", {})
            self.assertNotIn("-pie", env.get("LDFLAGS", "").split(), name)

    def test_workflows_delegate_rpm_builds(self):
        for workflow in (ROOT / ".github/workflows").glob("*.yml"):
            jobs = yaml.safe_load(workflow.read_text())["jobs"]
            for job in jobs.values():
                for step in job.get("steps", []):
                    self.assertNotRegex(step.get("run", ""), r"\brpmx\s+(build|rebuild|test|sign|repo)\b", workflow)

    def test_python_matrix_has_distinct_source_releases(self):
        for name, recipe in self.production.items():
            matrix = recipe.get("matrix", {})
            cells = matrix.get("axes", {}).get("python", [])
            if cells:
                with self.subTest(package=name):
                    self.assertIs(matrix.get("release-suffix"), True)
                    self.assertEqual(len({cell["slug"] for cell in cells}), len(cells))
                    for cell in cells:
                        self.assertRegex(cell["slug"], r"^[a-zA-Z0-9_.+-]+$")

    def test_shell_cases_use_script(self):
        for package, recipe in self.production.items():
            for section in [recipe, recipe["build"], *recipe["outputs"]]:
                for test in section.get("tests", []):
                    argv = test.get("argv", [])
                    if argv and Path(argv[0]).name in {"sh", "bash"}:
                        self.assertNotIn("-c", argv, (package, test["name"]))
