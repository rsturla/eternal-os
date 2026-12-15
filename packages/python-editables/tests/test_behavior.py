from contextlib import chdir
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from editables import EditableProject, EditableException


class EditableTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd()))
        self.enterContext(chdir(root))
        source = Path("source").resolve()
        (source / "src" / "mapped_package").mkdir(parents=True)
        (source / "src" / "mapped_package" / "__init__.py").write_text("VALUE = 42\n")
        (source / "src" / "mapped_package" / "child.py").write_text("VALUE = 'child'\n")
        self.source = source

    def test_source_changes(self):
        source = self.source
        project = EditableProject("eternal-fixture", source)
        project.map("mapped_package", "src/mapped_package")
        site_dir = Path("installed").resolve()
        site_dir.mkdir()
        for name, content in project.files():
            target = site_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        assert "editables" in project.dependencies()
        probe = "import site,sys; site.addsitedir(sys.argv[1]); import mapped_package, mapped_package.child; assert mapped_package.VALUE == int(sys.argv[2]); assert mapped_package.child.VALUE == 'child'"
        subprocess.run([sys.executable, "-I", "-c", probe, str(site_dir), "42"], check=True)
        # A fresh interpreter must see changed source, without rebuilding the mapping.
        (source / "src" / "mapped_package" / "__init__.py").write_text("VALUE = 314159\n")
        subprocess.run([sys.executable, "-I", "-c", probe, str(site_dir), "314159"], check=True)

    def test_path_entry(self):
        source = self.source
        path_project = EditableProject("path-fixture", source)
        path_project.add_to_path("src")
        assert any(str(source / "src") in content for _, content in path_project.files())

    def test_dotted_mapping(self):
        project = EditableProject("invalid-fixture", self.source)
        with self.assertRaises(EditableException):
            project.map("invalid.dotted", "src/mapped_package")


if __name__ == "__main__":
    unittest.main()
