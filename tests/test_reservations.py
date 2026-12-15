"""Crash, replay and contention tests for the local release ledger."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.adapters import reservations as ledger

REQUEST, INPUTS, OUTPUTS = ('a' * 64, 'b' * 64, 'c' * 64)


class Reservations(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'release ledger.db'
        ledger.initialise(self.path, 100)

    def reserve(self, request=REQUEST, inputs=INPUTS, floor=0):
        return ledger.reserve(self.path, request, inputs, verified_floor=floor)

    def test_parallel_sources_and_repeated_dispatch(self):
        requests = [f'{n:064x}' for n in range(16)] * 3
        with ThreadPoolExecutor(max_workers=8) as pool:
            releases = list(pool.map(self.reserve, requests))
        self.assertEqual(set(releases), set(range(101, 117)))
        self.assertEqual(releases, releases[:16] * 3)

    def test_crash_after_commit_before_dispatch(self):
        subprocess.run([sys.executable, '-c', '''
import os, sys
from pathlib import Path
from eternal_build.adapters import reservations
reservations.reserve(Path(sys.argv[1]), sys.argv[2], sys.argv[3], verified_floor=100)
os._exit(0)
''', self.path, REQUEST, INPUTS], cwd=ROOT / 'scripts', check=True)
        self.assertEqual(self.reserve(floor=200), 101)
        self.assertEqual(self.reserve('d' * 64, floor=10), 201)
        with self.assertRaises(ledger.Conflict):
            self.reserve(inputs='e' * 64, floor=300)
        self.assertEqual(self.reserve('f' * 64), 301)

    def test_conflict_persists_even_for_original_result(self):
        release = self.reserve()
        with self.assertRaises(ValueError):
            ledger.record(self.path, REQUEST, release + 1, OUTPUTS)
        for _ in range(2):
            ledger.record(self.path, REQUEST, release, OUTPUTS)
        for outputs in ('d' * 64, OUTPUTS):
            with self.assertRaises(ledger.Conflict):
                ledger.record(self.path, REQUEST, release, outputs)
        with self.assertRaises(ledger.Conflict):
            self.reserve()
        self.assertEqual(self.reserve('e' * 64), 102)

    def test_never_reset_or_wrap(self):
        with self.assertRaises(FileExistsError):
            ledger.initialise(self.path, 0)
        with self.assertRaises(ValueError):
            self.reserve(floor=True)
        self.assertEqual(self.reserve(floor=ledger.MAX_RELEASE - 1), ledger.MAX_RELEASE)
        with self.assertRaises(ValueError):
            self.reserve('e' * 64)
        self.path.unlink()
        with self.assertRaises(sqlite3.OperationalError):
            self.reserve()
        self.assertFalse(self.path.exists())
        self.path.touch()
        with self.assertRaisesRegex(ValueError, 'incompatible'):
            self.reserve()
