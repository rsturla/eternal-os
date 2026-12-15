"""Compare resolved test inputs without changing the release gate."""

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from .test_candidate_release import candidate_fixture, TREE
else:
    from test_candidate_release import candidate_fixture, TREE

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.planner.acceptance import compare, installed_test_edit
    from eternal_build.services.acceptance_audit import collect


class AcceptanceAudit(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.previous = candidate_fixture(self.root / 'old')

    def test_changed_tree_with_the_same_installed_inputs_is_equivalent(self):
        tree = 'c' * 40
        current = candidate_fixture(self.root / 'new', tree=tree)
        result = subprocess.check_output([
            ROOT / 'scripts/eternal-build', 'candidate', 'compare-tests',
            '--before', self.previous, '--before-tree', TREE, '--after', current, '--after-tree', tree,
        ])
        rows = json.loads(result)['decisions']
        self.assertEqual([(row['arch'], row['action']) for row in rows],
                         [('x86_64', 'equivalent'), ('aarch64', 'equivalent')])

    def test_provider_test_and_policy_changes_are_independent(self):
        old = collect(self.previous, TREE)['probe', 'x86_64']
        self.assertEqual(compare(None, old), ['new-target'])
        self.assertEqual(compare(old, replace(old, providers=[])), ['installed-providers'])
        self.assertEqual(compare(old, replace(old, policy='')), ['execution-policy'])
        self.assertEqual(compare(old, replace(old, profile='other')), ['profile'])
        changed_test = dict(old.definition, sha256='c' * 64)
        self.assertEqual(compare(old, replace(old, definition=changed_test)), ['test'])
        self.assertEqual(compare(old, replace(old, binaries={'other': 'b' * 64})), ['binary'])
        self.assertEqual(compare(old, replace(old, sources=[])), ['source'])

    def test_audit_rejects_unverified_rpm_bytes(self):
        next((self.previous / 'packages/probe/aarch64').glob('*.rpm')).write_bytes(b'altered')
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            collect(self.previous, TREE)


class InstalledTestEdit(unittest.TestCase):
    def test_only_top_level_and_output_acceptance_can_change(self):
        recipe = b"""package: {name: lib}
build:
  tests: [{name: compile}]
outputs:
  - name: lib
    tests: [{name: installed}]
tests: [{name: smoke}]
"""
        for field in (b'installed', b'smoke'):
            self.assertTrue(installed_test_edit(recipe, recipe.replace(field, b'changed')))
        for field in (b'compile', b'lib'):
            self.assertFalse(installed_test_edit(recipe, recipe.replace(field, b'changed')))
        self.assertFalse(installed_test_edit(recipe, recipe))
        self.assertFalse(installed_test_edit(recipe, recipe + b'tests: []\n'))
        self.assertFalse(installed_test_edit(recipe, b'outputs: ['))
        alias = b'tests: &shared [{name: smoke}]\nbuild: {tests: *shared}\n'
        self.assertFalse(installed_test_edit(alias, alias.replace(b'smoke', b'changed')))
