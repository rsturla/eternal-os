"""Cross-runtime contract for immutable execution identities."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.domain import identity

VECTORS = json.loads((ROOT / 'tests/fixtures/identity.json').read_text())


def invalid():
    yield from ('null', '[]', '"x"')
    for vector in VECTORS:
        text = vector['text']
        yield text + '\n'
        yield text.replace(':', ': ', 1)
        yield text.replace('schema', r'\u0073chema')
        yield text.replace('{', '{' + text[1:text.index(',')] + ',', 1)
        yield '{"schema":"unknown",' + text[1:]
        yield text.replace('/v1', '/v2')
        record = json.loads(text)
        yield json.dumps(dict(record, extra='1'), sort_keys=True, separators=(',', ':'))
        for key in record:
            for value in [None, 1, [], '0', 'é', record[key] + '\n']:
                yield json.dumps({**record, key: value}, sort_keys=True, separators=(',', ':'))
            yield json.dumps({k: v for k, v in record.items() if k != key}, separators=(',', ':'))


class ExecutionIdentity(unittest.TestCase):
    def test_vectors(self):
        for vector in VECTORS:
            record = identity.read(vector['text'].encode())
            self.assertEqual(identity.digest(dict(reversed(list(record.items())))), vector['digest'])
            with self.assertRaises(TypeError):
                record['schema'] = 'modified'
        for text in invalid():
            with self.subTest(text=text), self.assertRaises(ValueError):
                identity.read(text.encode())

    def test_revision_binds_each_field(self):
        record = json.loads(VECTORS[0]['text'])
        fields = {k: v for k, v in record.items() if k != 'schema'}
        self.assertEqual(identity.canonical(identity.revision(**fields)), VECTORS[0]['text'].encode())
        with self.assertRaises(ValueError):
            identity.verify_assignment(record, VECTORS[0]['digest'], now=99)
        for key in fields:
            changed = {**record, key: '2' + record[key][1:]}
            self.assertNotEqual(identity.digest(changed), VECTORS[0]['digest'])

    def test_fence_attempt_and_expiry(self):
        args = (VECTORS[0]['digest'], 'e' * 64, 100)
        with self.assertRaises(ValueError):
            identity.assign(args[0], args[1], '100', now=99)
        first = identity.assign(*args, now=99)
        retry = identity.assign(*args, now=99)
        self.assertEqual(identity.read(identity.canonical(first)), first)
        current = identity.digest(retry)
        for now in (-1, True):
            with self.assertRaises(ValueError):
                identity.verify_assignment(retry, current, now=now)
        identity.verify_assignment(retry, current, now=99)
        with self.assertRaises(ValueError):
            identity.verify_assignment(first, current, now=99)
        with self.assertRaises(ValueError):
            identity.verify_assignment(retry, current, now=100)
        with self.assertRaises(ValueError):
            identity.assign(*args, now=100)

    def test_worker(self):
        node = shutil.which('node')
        if not node:
            if os.getenv('GITHUB_ACTIONS'):
                self.fail('CI requires Node 20 or later to validate the Worker identity contract')
            self.skipTest('requires Node 20 or later')
        subprocess.run([node, 'tests/identity.mjs'],
                       input=json.dumps(list(invalid())), text=True, check=True, cwd=ROOT)
