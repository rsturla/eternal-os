"""Interrupt private staging promotion, recover, and replay stale writers."""

from hashlib import sha256
import os
from pathlib import Path
import secrets
import sys
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from .test_candidate_release import candidate_fixture, SHA
else:
    from test_candidate_release import candidate_fixture, SHA

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.adapters import objects, staging_pointer
    from eternal_build.services import shadow, staging_channel as channel


class Memory:
    def __init__(self):
        self.item = None

    def read(self):
        return self.item

    def replace(self, previous, body):
        if previous != (self.item[0] if self.item else None):
            return False
        self.item = sha256(body).hexdigest(), body
        return True


class Channel(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = objects.Local(self.root / 'store')
        self.pointer = Memory()

    def build(self, label):
        tree = label * 40
        source = candidate_fixture(self.root / label, tree=tree)
        return channel.Candidate(shadow.mirror(self.store, source, tree, SHA), tree, SHA)

    def exercise(self):
        first, second = self.build('a'), self.build('b')
        initial = channel.switch(self.store, self.pointer, None, first)
        reader = channel.pin(self.pointer)
        original_tag, original_body = self.pointer.read()
        next_view = channel.switch(self.store, self.pointer, initial, second)
        self.assertFalse(self.pointer.replace(original_tag, original_body))
        self.assertEqual(channel.pin(self.pointer), next_view)
        # A reader that started before the switch must still obtain the old view.
        shadow.restore(self.store, reader.current.root, self.root / 'reader', first.tree, SHA)
        self.assertEqual(channel.switch(self.store, self.pointer, initial, second), next_view)
        restored = channel.switch(self.store, self.pointer, next_view, first, rollback=True)
        self.assertTrue(restored.fenced)
        self.assertEqual(restored.version, 3)
        self.assertEqual(restored.current, first)
        self.assertFalse(self.pointer.replace(None, original_body))
        self.assertFalse(self.pointer.replace(original_tag, original_body))
        with self.assertRaisesRegex(ValueError, 'stale'):
            channel.switch(self.store, self.pointer, initial, second)
        with self.assertRaisesRegex(ValueError, 'fenced'):
            channel.switch(self.store, self.pointer, restored, second)
        self.assertEqual(channel.pin(self.pointer), restored)

    def test_resume_and_rollback(self):
        self.exercise()

    def test_older_publisher_loses_race_after_readback(self):
        first, second, third = map(self.build, 'abc')
        parent = channel.switch(self.store, self.pointer, None, first)
        replace = self.pointer.replace

        def race(previous, body):
            self.pointer.replace = replace
            channel.switch(self.store, self.pointer, parent, third)
            return replace(previous, body)

        self.pointer.replace = race
        with self.assertRaisesRegex(ValueError, 'stale'):
            channel.switch(self.store, self.pointer, parent, second)
        self.assertEqual(channel.pin(self.pointer).current, third)

    def test_partial_upload_leaves_previous_view_live(self):
        parent = channel.switch(self.store, self.pointer, None, self.build('a'))
        second = self.build('b')
        manifest = shadow.inventory(self.store, second.root)['candidate.json']
        (self.store.root / manifest.key).unlink()
        with self.assertRaises(FileNotFoundError):
            channel.switch(self.store, self.pointer, parent, second)
        self.assertEqual(channel.pin(self.pointer), parent)

    @unittest.skipUnless(os.getenv('RUN_R2_STAGING') == '1', 'private staging credentials required')
    def test_private_pointer(self):
        self.store = objects.R2(os.environ['CLOUDFLARE_ACCOUNT_ID'], os.environ['R2_STAGING_BUCKET'])
        self.pointer = staging_pointer.R2Pointer(self.store, secrets.token_hex(16))
        self.exercise()
