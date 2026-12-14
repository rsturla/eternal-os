"""Check shared source profiles and distinguish missing inputs from broken resolution."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('recipe_inputs', ROOT / 'scripts/recipe-inputs.py')
INPUTS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(INPUTS)


class RecipeInputs(unittest.TestCase):
    def test_readiness_preserves_profile_policy_and_only_defers_solver_failures(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            recipe = root / 'package.yaml'
            recipe.write_text('build:\n  root:\n    profile: profile.yaml\n')
            profile = {'archs': ['x86_64', 'aarch64'], 'packages': {'install': ['tool >= 2']},
                       'repositories': [{'id': 'eternal', 'baseurl': 'https://old.invalid/$basearch', 'exclude': ['old*']},
                                        {'id': 'seed', 'baseurl': 'https://seed.invalid/$basearch', 'exclude': ['openssl*']}]}
            (root / 'profile.yaml').write_text(yaml.safe_dump(profile))
            for index, (code, message, blocked) in enumerate([
                (None, None, False),
                ('RPMX-ROOT-007', 'build test upstream preparation: Failed to resolve the transaction: missing tool', True),
                ('RPMX-ROOT-007', 'repository metadata download failed', False),
                ('RPMX-ROOT-019', 'authentication failed', False),
                ('RPMX-INCLUDE-001', 'invalid recipe', False),
            ]):
                output = root / str(index)
                def execute(command, output):
                    self.assertIn('inputs', command)
                    self.assertIn('aarch64', command)
                    selected = yaml.safe_load((output / 'profile.yaml').read_text())
                    self.assertEqual(selected['repositories'][0]['baseurl'], 'file:///snapshot/$basearch')
                    self.assertEqual(selected['repositories'][0]['exclude'], ['old*'])
                    self.assertEqual(selected['repositories'][1], profile['repositories'][1])
                    self.assertEqual(selected['packages'], profile['packages'])
                    (output / 'run-report.json').write_text(json.dumps({
                        'outcome': 'failed' if code else 'passed',
                        'primary': {'code': code, 'message': message} if code else None}))
                    (output / 'stderr.log').write_text('detail')
                    return 4 if code else 0
                with self.subTest(code=code, message=message), patch.object(INPUTS, 'run_solver', side_effect=execute):
                    if code and not blocked:
                        with self.assertRaises(RuntimeError):
                            INPUTS.resolve('rpmx', recipe, 'aarch64', 'file:///snapshot', root / 'cas', output, 100)
                    else:
                        result = INPUTS.resolve('rpmx', recipe, 'aarch64', 'file:///snapshot', root / 'cas', output, 100)
                        self.assertEqual(result is not None, blocked)

    def test_source_worker_must_match_the_planned_roots_and_payloads(self):
        def record(repository, checksum):
            return dict(document='rpmx-build-inputs', version=1, recipe='recipe', target='x86_64',
                        payloads=[checksum], inputs=dict(root=dict(closure_digest=repository,
                        repositories=[dict(id='eternal', baseurl=repository)],
                        packages={'x86_64': [dict(name='make', evr='1:4.4.1-1.eternal', checksum=checksum)]})))

        planned = record('file:///planner', 'fresh')
        prepared = record('file:///worker', 'fresh')
        INPUTS.verify_resolution(planned, prepared, 'x86_64')
        self.assertEqual(planned, record('file:///planner', 'fresh'))
        for changed in (record('file:///worker', 'stale'), prepared | {'recipe': 'other'},
                        prepared | {'target': 'aarch64'}, prepared | {'payloads': ['extra']},
                        prepared | {'inputs': prepared['inputs'] | {'sysroot': prepared['inputs']['root']}},
                        prepared | {'inputs': prepared['inputs'] | {'tests': {'t': prepared['inputs']['root']}}}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                INPUTS.verify_resolution(planned, changed, 'x86_64')

    def test_missing_report_and_timeout_are_fatal(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = ('rpmx', root / 'tool/package.yaml', 'x86_64', root / 'profile', root / 'cas', root)
            for report in (None, [], {}, {'primary': None}, {'outcome': 'failed', 'primary': 'boom'}):
                def execute(command, output):
                    (output / 'stderr.log').write_text('killed')
                    (output / 'run-report.json').write_text(json.dumps(report))
                    return -9
                with self.subTest(report=report), patch.object(INPUTS, 'run_solver', side_effect=execute), \
                        self.assertRaisesRegex(RuntimeError, 'exit -9.*killed'):
                    INPUTS.resolve_profile(*args)
            with patch.object(INPUTS, 'run_solver', side_effect=subprocess.TimeoutExpired('rpmx', 1200)), \
                    self.assertRaisesRegex(RuntimeError, 'timed out for tool/x86_64'):
                INPUTS.resolve_profile(*args)
            self.assertFalse((root / 'run-report.json').exists())

    def test_timeout_retains_both_logs(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'evidence'
            with self.assertRaises(subprocess.TimeoutExpired):
                INPUTS.run_solver(['sh', '-c', 'echo partial; echo detail >&2; sleep 30 & wait'],
                                  output, timeout=0.5)
            self.assertEqual((output / 'stdout.log').read_text(), 'partial\n')
            self.assertEqual((output / 'stderr.log').read_text(), 'detail\n')
