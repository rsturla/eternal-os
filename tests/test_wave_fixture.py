"""Fast checks for native fixture caching, without Podman or a compiler."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import wave_fixture as fixture
else:
    import wave_fixture as fixture


class ToolMirror(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cas = self.root / 'cas'
        self.key = hashlib.sha512(b'tool').hexdigest()
        self.file = self.cas / 'sha512' / self.key
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(b'tool')
        self.record = {'target': 'arch', 'payloads': ['sha512:' + self.key]}
        self.index = self.enterContext(patch.object(fixture.subprocess, 'run'))

    def test_only_locked_rpms_enter_the_mirror(self):
        (self.file.parent / 'unrelated').write_bytes(b'other')
        fixture.mirror(self.record, 'arch', self.cas, self.root)
        self.assertEqual(list((self.root / 'arch').iterdir()), [self.root / 'arch' / (self.key + '.rpm')])
        self.index.assert_called_once()

    def test_bad_lock_or_checksum_cannot_create_an_index(self):
        for i, payloads in enumerate(([], ['sha512:../escape'], ['sha512:' + 'a' * 128], self.record['payloads'])):
            self.file.write_bytes(b'corrupt')
            with self.assertRaises((ValueError, FileNotFoundError)):
                fixture.mirror(dict(self.record, payloads=payloads), 'arch', self.cas, self.root / str(i))
        with self.assertRaises(ValueError):
            fixture.mirror(self.record, 'other', self.cas, self.root)
        self.index.assert_not_called()

    def test_resolve_again_with_only_valid_cached_bytes(self):
        cache = self.root / 'cache'
        saved = cache / 'payloads/sha512'
        saved.mkdir(parents=True)
        (saved / self.key).write_bytes(b'tool')
        (saved / ('0' * 128)).write_bytes(b'corrupt')

        def resolve(rpmx, recipe, arch, repository, cas, output, release):
            self.assertEqual(list((cas / 'sha512').iterdir()), [cas / 'sha512' / self.key])
            (output / 'inputs').mkdir(parents=True)
            (output / 'inputs/arch.json').write_text(json.dumps(self.record))

        fixture.tools(self.root, resolve, 'arch', 'rpmx', self.root, cache)
        self.assertEqual(list(saved.iterdir()), [saved / self.key])


class BaselineCache(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = root / 'work'
        self.seed = root / 'seed'
        self.destination = root / 'restored'
        self.key = dict(arch='x86_64', tree='tree', rpmx='tool', release=100, packages=['a'])
        (self.work / 'transaction').mkdir(parents=True)
        (self.work / 'transaction/state.json').write_text(json.dumps(
            dict(arches=['x86_64'], tree='tree', pending=[], build_release=100, builds={'a': {'wave': 0}})))
        for name in ('prepared-w0', 'binary-w0', 'source-w0'):
            directory = self.work / 'artifacts' / name
            directory.mkdir(parents=True)
            (directory / 'data').write_bytes(b'content')
        fixture.save(self.seed, self.work, self.key)

    def restore(self, key):
        return fixture.restore(self.seed, self.destination, key, lambda path: json.loads(path.read_bytes()))

    def test_inconsistent_state_misses_even_with_a_matching_file_inventory(self):
        path = self.work / 'transaction/state.json'
        state = json.loads(path.read_bytes())
        for change in ({'build_release': 99}, {'builds': {}}, {'builds': {'a': {'wave': 1}}}):
            with self.subTest(change=change):
                path.write_text(json.dumps(dict(state, **change)))
                fixture.save(self.seed, self.work, self.key)
                self.assertFalse(self.restore(self.key))
                self.assertFalse(self.destination.exists())
        with self.subTest('invalid state'):
            def invalid(path):
                raise ValueError('incomplete build targets')
            self.assertFalse(fixture.restore(self.seed, self.destination, self.key, invalid))

    def test_preserve_evidence_without_build_root_archives(self):
        self.assertTrue(self.restore(self.key))
        self.assertEqual(sorted(p.name for p in (self.destination / 'artifacts').iterdir()),
                         ['binary-w0', 'source-w0'])

    def test_changed_inputs_and_partial_or_corrupt_output_are_misses(self):
        for name in self.key:
            self.assertFalse(self.restore(dict(self.key, **{name: 'changed'})))
        data = self.seed / 'work/artifacts/binary-w0/data'
        data.write_bytes(b'bad')
        self.assertFalse(self.restore(self.key))
        data.unlink()
        self.assertFalse(self.restore(self.key))
        data.symlink_to(self.work / 'artifacts/binary-w0/data')
        self.assertFalse(self.restore(self.key))
        self.assertFalse(self.destination.exists())
