import tempfile
import unittest
from pathlib import Path
from pathspec import GitIgnoreSpec, PathSpec


class BehaviorTests(unittest.TestCase):
    def test_ignore_rules(self):
        rules = [
            "*.pyc",
            "__pycache__/",
            "build/",
            "!build/keep.txt",
            "/root-only.txt",
            "secret/**",
        ]
        spec = GitIgnoreSpec.from_lines(rules)
        for path in [
            "module.pyc",
            "nested/module.pyc",
            "__pycache__/cache",
            "build/result",
            "root-only.txt",
            "secret/nested/key",
        ]:
            assert spec.match_file(path), path
        for path in ["module.py", "build/keep.txt", "nested/root-only.txt", "public/key"]:
            assert not spec.match_file(path), path
        assert set(spec.match_files(["a.pyc", "a.py", "build/result"])) == {
            "a.pyc",
            "build/result",
        }

    def test_tree(self):
        files = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (files / "sub").mkdir(parents=True)
        (files / "keep.py").write_text("pass\n")
        (files / "sub" / "drop.pyc").write_bytes(b"cache")
        matched = set(PathSpec.from_lines("gitwildmatch", ["*.pyc"]).match_tree_files(files))
        assert matched == {"sub/drop.pyc"}, matched

    def test_escaping(self):
        escaped = GitIgnoreSpec.from_lines(
            [r"\#literal", r"\!literal", "[ab].txt", "**/generated/*"]
        )
        for path in ["#literal", "!literal", "a.txt", "sub/generated/object"]:
            assert escaped.match_file(path), path
        assert not escaped.match_file("c.txt")


if __name__ == "__main__":
    unittest.main()
