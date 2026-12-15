"""Exercise the no-build route against a real checkout and rolling manifest."""

import argparse
from contextlib import chdir
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.adapters import github
    from eternal_build.evidence import provenance
    from eternal_build.services import refresh


class WorkflowChecks(unittest.TestCase):
    def test_only_dispatch_can_approve_a_plan_after_validation(self):
        workflows = ROOT / '.github/workflows'
        jobs = yaml.safe_load((workflows / 'ci.yml').read_text())['jobs']
        self.assertEqual(jobs['plan']['needs'], 'freshness')
        self.assertEqual(set(jobs['packages']['needs']), {'lint', 'commits', 'freshness', 'plan'})
        gate = jobs['packages']['if']
        for check in ('lint', 'commits', 'freshness'):
            self.assertIn(f"needs.{check}.result == 'success'", gate)
        self.assertIn("needs.plan.result == 'skipped' && needs.freshness.outputs.prepared != ''", gate)
        self.assertIn("needs.freshness.outputs.prepared == ''", jobs['plan']['if'])
        self.assertEqual(jobs['blocked']['permissions'], {'statuses': 'write'})
        plan = yaml.safe_load((workflows / '_plan-transaction.yml').read_text())
        self.assertEqual(set(plan['permissions'].values()), {'read'})
        self.assertNotIn('github dispatch', str(plan))
        self.assertNotIn('github status', str(plan))


class Preflight(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                                        '-c', 'commit.gpgsign=false', *args], text=True).strip()

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(provenance, 'ROOT', root))
        self.enterContext(patch.dict(os.environ, ETERNAL_METADATA_KEY=''))
        self.status = self.enterContext(patch.object(github, 'status'))
        self.outputs = self.enterContext(patch.object(github, 'outputs'))
        shutil.copytree(ROOT / 'scripts', root / 'scripts')
        (root / '.rpmx-canary').write_text('smoke\n')
        recipe = root / 'packages/smoke/package.yaml'
        recipe.parent.mkdir(parents=True)
        recipe.touch()
        self.policy = root / 'rebuild-requirements.yaml'
        self.policy.write_text('schema: 1\nrequirements: []\n')
        self.git('init', '-q')
        self.git('add', '.')
        self.git('commit', '-qm', 'repo: fixture')
        base = self.git('rev-parse', 'HEAD')
        (root / 'build-state.json').write_text(json.dumps({'commit': base, 'hashes': {}}))
        (root / 'README.md').touch()
        self.git('add', 'README.md')
        self.git('commit', '-qm', 'docs: update guide')
        self.args = argparse.Namespace(base=base, published=root.as_uri(), queue=False)

    def test_installed_test_edit_uses_published_rpms_without_building(self):
        recipe = Path('packages/smoke/package.yaml')
        recipe.write_text('outputs: [{name: smoke, tests: [{name: first}]}]\n')
        self.git('commit', '-qam', 'smoke: original')
        self.args.base = self.git('rev-parse', 'HEAD')
        Path('build-state.json').write_text(json.dumps({'commit': self.args.base}))
        recipe.write_text(recipe.read_text().replace('first', 'changed'))
        self.git('commit', '-qam', 'smoke: change test')
        for queue in (False, True):
            self.args.queue = queue
            github.preflight(self.args)
            self.outputs.assert_called_with(dict(empty=True, test_packages=['smoke'], published_commit=self.args.base))
        self.outputs.reset_mock()
        recipe.write_text(recipe.read_text() + 'build: {packages: [gcc]}\n')
        self.git('commit', '-qam', 'smoke: change build')
        github.preflight(self.args)
        self.outputs.assert_not_called()

    def test_docs_only_pr_and_queue_defer_status_until_validation(self):
        for queue in (False, True):
            self.args.queue = queue
            github.preflight(self.args)
            self.outputs.assert_called_with({'empty': True})
        self.status.assert_not_called()

    def test_unpublished_pr_falls_back_but_outages_fail(self):
        for code in (404, 503):
            error = urllib.error.HTTPError('url', code, 'error', {}, None)
            self.addCleanup(error.close)
            with patch.object(refresh.repository, 'read_remote', side_effect=error):
                if code == 404:
                    github.preflight(self.args)
                else:
                    with self.assertRaises(urllib.error.HTTPError):
                        github.preflight(self.args)
        self.status.assert_not_called()
        self.outputs.assert_not_called()

    def test_queue_must_wait_for_previous_publication(self):
        self.args.queue = True
        with patch.object(refresh, 'queue_baseline', side_effect=ValueError('behind')):
            with self.assertRaisesRegex(ValueError, 'behind'):
                github.preflight(self.args)
        self.status.assert_not_called()
        self.outputs.assert_not_called()

    def test_canary_recipe_and_repairs_require_normal_planning(self):
        for path in (Path('.rpmx-revision'), Path('packages/smoke/patch')):
            path.touch()
            github.preflight(self.args)
            path.unlink()
        self.policy.write_text('schema: 1\nrequirements: [{capability: "rpmx(component:cc)", minimum: "2"}]\n')
        github.preflight(self.args)
        with patch.object(provenance, 'load', side_effect=ModuleNotFoundError(name='yaml')):
            github.preflight(self.args)
        self.status.assert_not_called()
        self.outputs.assert_not_called()

    def test_invalid_policy_or_unsigned_pinned_generation_cannot_pass(self):
        with patch.dict(os.environ, ETERNAL_METADATA_KEY='required'):
            with self.assertRaisesRegex(ValueError, 'signed generation'):
                github.preflight(self.args)
        self.policy.write_text('schema: 1\nrequirements: {}\n')
        with self.assertRaisesRegex(ValueError, 'must be a list'):
            github.preflight(self.args)
        self.status.assert_not_called()
        self.outputs.assert_not_called()
