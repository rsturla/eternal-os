"""Exercise the public commands from outside a checkout."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'


class BuildCLI(unittest.TestCase):
    def test_dispatch_builds_requests_and_derives_missing_commit(self):
        with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
            from eternal_build import cli
        parser = cli.parser()
        for command, expected in [
                ('init --state s --build-release 1', 'Initialise'),
                ('resume --previous p --state s --artifacts a --build-release 1', 'Resume'),
                ('reuse --previous p --state s --artifacts a --build-release 1', 'Resume'),
                ('execute --state s --artifacts a --output o', 'Execute'),
                ('worker prepare --package probe --output o', 'Prepare'),
                ('worker rebuild --bundle b --inputs i --arch x86_64 --output o', 'Rebuild'),
                ('worker accept-batch --arch x86_64 --state s --artifacts a --repository r --packages [] --output o', 'Acceptance'),
                ('worker native-batch --batch b --assignment a --state s --expected d --inputs i '
                 '--output o --cache c', 'NativeBatch'),
                ('worker verify-native --batch b --assignment a --state s --expected d --inputs i '
                 '--output o --package probe', 'VerifyNative'),
                ('worker verify --bundle b --output o', 'Verify'),
                ('advance --state s --artifacts a', 'Advance'),
                ('candidate pack --state s --artifacts a --output o', 'Export'),
                ('publish --candidate c --base-url url --source-sha sha --output o', 'Release')]:
            with self.subTest(command=command), patch.object(cli.transaction, 'capture', return_value='head\n'):
                args = parser.parse_args(command.split())
                seen = []
                args.function = seen.append
                cli.dispatch(args)
                self.assertEqual(type(seen[0]).__name__, expected)
                if expected in ('Initialise', 'Resume'):
                    self.assertEqual(seen[0].commit, 'head')

    def test_invalid_recipe_lists_fail_before_repository_assembly(self):
        with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
            from eternal_build import cli
        for packages in ('{}', 'null', '["a","a"]', '[1]', '"a"'):
            with self.subTest(packages=packages), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(cli.transaction, 'catalog', return_value={'a': {}}), \
                    patch.object(cli.transaction, 'run') as run:
                args = cli.parser().parse_args(['init', '--state', tmp + '/state', '--build-release', '1',
                                                '--commit', 'test', '--packages', packages])
                with self.assertRaisesRegex(ValueError, 'JSON array'):
                    cli.dispatch(args)
                run.assert_not_called()

    def test_commands_and_legacy_wrappers_work_before_tool_setup(self):
        for entry, args in [('eternal-build', ['github', 'candidate']), ('actions-build.py', ['candidate']),
                            ('build-waves.py', ['--empty-baseline']), ('eternal-build', ['bootstrap']),
                            ('eternal-build', ['worker', 'accept-batch']), ('eternal-build', ['resume']),
                            ('eternal-build', ['publish']), ('eternal-build', ['verify'])]:
            with self.subTest(command=args):
                result = subprocess.run([sys.executable, '-S', SCRIPTS / entry, *args, '--help'],
                                        cwd='/', text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('usage:', result.stdout)

    def test_no_publication_arguments_on_empty_baseline(self):
        result = subprocess.run([SCRIPTS / 'eternal-build', 'bootstrap', '--output', 'release'],
                                cwd='/', text=True, capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn('unrecognized arguments', result.stderr)

    def test_timing_and_failure_type_are_separate_from_json_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.json'
            path.write_text('{"schema":1,"catalog":{}}')
            result = subprocess.run([SCRIPTS / 'eternal-build', 'plan', '--state', path],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, '')
            start, end = [json.loads(line) for line in result.stderr.splitlines() if line.startswith('{')]
            self.assertEqual(start, {'event': 'started', 'operation': 'plan'})
            self.assertEqual(end['event'], 'failed')
            self.assertEqual(end['error_type'], 'IncompatibleState')
            self.assertGreaterEqual(end['duration_ms'], 0)
            self.assertNotIn(tmp, json.dumps(end))

    def test_offline_and_legacy_commands_agree(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'wave.json'
            path.write_text(json.dumps({'arch': 'x86_64', 'candidates': [], 'missing': {'app': ['lib']},
                                        'ready': [], 'unresolved': {}}))
            for name in ('eternal-build', 'build-transaction.py'):
                cmd = [SCRIPTS / name, 'explain', '--state', path]
                result = subprocess.check_output([*cmd, 'app'], cwd=tmp)
                self.assertEqual(json.loads(result)['packages']['app']['missing'], ['lib'])
                error = subprocess.run([*cmd, 'unknown'], cwd=tmp, capture_output=True, text=True)
                self.assertEqual(error.returncode, 1)
                self.assertIn('unknown bootstrap recipe', error.stderr)
                self.assertNotIn('Traceback', error.stderr)
