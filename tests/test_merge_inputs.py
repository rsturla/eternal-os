"""Exercise recipe-level freshness on real, diverging Git histories."""

import argparse
from contextlib import chdir
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'scripts'), *sys.path]):
    from eternal_build.adapters import github
    from eternal_build.services import integration
    from eternal_build.planner.inputs import check_group, check_overlap


class MergeInputs(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(['git', '-C', self.root, *args], text=True).strip()

    def change(self, path):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(path)
        self.git('add', path)
        self.git('commit', '-qm', path)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.org')
        (self.root / 'scripts').mkdir()
        for name in ('check-commits.sh', 'list-packages.sh'):
            shutil.copy(Path(__file__).resolve().parents[1] / 'scripts' / name, self.root / 'scripts')
        self.git('add', 'scripts')
        self.change('packages/a/package.yaml')
        self.git('switch', '-qc', 'topic')
        self.change('packages/a/patch')
        self.git('switch', '-q', 'main')

    def test_independent_recipe_and_docs_allow_exact_group(self):
        self.change('packages/a/README.md')
        self.change('packages/b/package.yaml')
        self.git('switch', '-qc', 'group')
        self.git('merge', '-q', '--no-edit', 'topic')
        check_group(self.root, 'main', 'topic', 'group')
        self.change('extra')
        with self.assertRaisesRegex(ValueError, 'one pull request'):
            check_group(self.root, 'main', 'topic', 'group')

    # The intentionally invalid title must not annotate the real workflow run.
    @patch.dict(os.environ, GITHUB_ACTIONS="false")
    def test_queue_adapter_binds_the_open_pr_to_the_tested_tree(self):
        self.change('packages/b/package.yaml')
        self.git('switch', '-qc', 'group')
        self.git('merge', '-q', '--no-edit', 'topic')
        self.git('remote', 'add', 'origin', str(self.root))
        head = self.git('rev-parse', 'topic')
        pull = {'title': 'a: add patch', 'state': 'open', 'base': {'ref': 'main'},
                'head': {'sha': head, 'ref': 'topic', 'repo': {'full_name': 'owner/repo'}}}
        args = argparse.Namespace(pr_number=42, base='main', commit='group')
        with (chdir(self.root), patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo'),
              patch.object(github, 'api', return_value=pull) as api,
              patch.object(github, 'outputs') as outputs):
            github.freshness(args)
            api.assert_called_once_with('pulls/42')
            outputs.assert_called_once_with({'head': head, 'ref': 'topic', 'number': 42})
            pull['title'] = 'b: add patch'
            with self.assertRaises(subprocess.CalledProcessError):
                github.freshness(args)
            outputs.assert_called_once()
            base = self.git('rev-parse', 'main')
            with patch.dict(os.environ, GITHUB_REF_NAME=f'gh-readonly-queue/main/pr-42-{base}'):
                pull['base']['sha'] = self.git('rev-parse', 'main^')
                with self.assertRaises(subprocess.CalledProcessError):
                    github.status('a' * 40, 'success', 'accepted', 'https://example.org')
                api.assert_called_with('pulls/42')
                pull['title'] = 'a: apply patch'
                github.status('a' * 40, 'success', 'accepted', 'https://example.org')
                self.assertEqual(api.call_args.args[0], 'statuses/' + 'a' * 40)
            pull['base']['ref'] = 'other'
            with self.assertRaisesRegex(ValueError, 'targeting main'):
                github.freshness(args)

    def test_seed_repair_plans_from_rolling_but_checks_the_actual_group(self):
        parent = self.git('rev-parse', 'HEAD')
        self.change('packages/gengetopt/package.yaml')
        main = self.git('rev-parse', 'HEAD')
        self.git('switch', '-qc', 'repair')
        for path in ('bootstrap/README.md', 'scripts/eternal_build/adapters/github.py',
                     'scripts/eternal_build/evidence/seed.py', 'scripts/eternal_build/services/publication.py',
                     'tests/test_rolling_seed.py', 'tests/test_merge_inputs.py'):
            self.change(path)
        self.git('remote', 'add', 'origin', str(self.root))
        head = self.git('rev-parse', 'HEAD')
        tree = self.git('rev-parse', 'HEAD^{tree}')
        group = f'gh-readonly-queue/main/pr-225-{main}'
        state = dict(commit=parent, published=dict(commit=parent), unpublished=[])
        pull = dict(title='release: fix seed signing', state='open', base=dict(ref='main'),
                    head=dict(sha=head, ref='repair', repo=dict(full_name='owner/repo')))
        args = argparse.Namespace(pr_number=None, base=main, commit=head)
        with (chdir(self.root), patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo', INTEGRATION_URL='url',
                                          GITHUB_REF='refs/pull/225/merge', GITHUB_REF_NAME=group),
              patch.multiple(github, SEED_PARENT=parent, SEED_MAIN=main, SEED_GROUP=group),
              patch.object(integration, 'read', return_value=dict(state=state)),
              patch.object(github, 'api', return_value=pull) as api,
              patch.object(github, 'outputs') as outputs):
            github.freshness(args)
            outputs.assert_called_once_with({'base': parent})
            outputs.reset_mock()
            args.pr_number = 225
            github.freshness(args)
            outputs.assert_any_call({'base': parent})
            outputs.assert_any_call({'head': head, 'ref': 'repair', 'number': 225})
            for change in [dict(unpublished=['pending']), dict(commit='other'), dict(published=dict(commit='other'))]:
                with patch.dict(state, change), self.assertRaisesRegex(ValueError, 'previous release'):
                    github.freshness(args)
            args.pr_number = 226
            with self.assertRaisesRegex(ValueError, 'previous release'):
                github.freshness(args)

            marker = dict(id=1, expired=False, name=f'queued-tree-{tree}', workflow_run=dict(id=2))
            run = dict(event='merge_group', path='.github/workflows/ci.yml', repository=pull['head']['repo'],
                       head_branch=group, head_sha=head)
            api.side_effect = [dict(artifacts=[marker]), run, dict(commit=dict(tree=dict(sha=tree)))]
            self.assertEqual(github.queued_source(tree, parent), head)
            api.side_effect = [dict(artifacts=[marker]), dict(run, head_branch=group.replace('225-', '226-'))]
            self.assertIsNone(github.queued_source(tree, parent))
            self.change('packages/other/package.yaml')
            self.assertFalse(github.seed_repair_tree('HEAD'))

    def test_queue_ci_title_ignores_previous_package_merge(self):
        self.git('switch', '-qc', 'ci')
        self.change('scripts/new-check')
        self.git('switch', '-q', 'main')
        old = self.git('rev-parse', 'HEAD')
        self.change('packages/brotli/package.yaml')
        base = self.git('rev-parse', 'HEAD')
        self.git('merge', '-q', '--no-edit', 'ci')
        pull = {'title': 'ci: improve checks', 'base': {'sha': old}}
        with (chdir(self.root), patch.dict(os.environ, GITHUB_REF_NAME=f'gh-readonly-queue/main/pr-42-{base}'),
              patch.object(github, 'api', return_value=pull) as api):
            github.status(self.git('rev-parse', 'HEAD'), 'success', 'accepted', 'https://example.org')
            self.assertTrue(api.call_args.args[0].startswith('statuses/'))
            os.environ['GITHUB_REF_NAME'] = 'gh-readonly-queue/main/pr-42-invalid'
            with self.assertRaisesRegex(ValueError, 'invalid merge group'):
                github.status('a' * 40, 'success', 'accepted', 'https://example.org')

    def test_same_package_needs_rebase_even_when_files_do_not_conflict(self):
        self.change('packages/a/files/README.md')
        with self.assertRaisesRegex(ValueError, 'rebase overlapping recipes: a'):
            check_overlap(self.root, 'main', 'topic')

    def test_rename_keeps_old_owner(self):
        self.git('mv', 'packages/a', 'packages/b')
        self.git('commit', '-qm', 'rename')
        with self.assertRaisesRegex(ValueError, 'overlapping'):
            check_overlap(self.root, 'main', 'topic')
