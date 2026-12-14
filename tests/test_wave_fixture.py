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
