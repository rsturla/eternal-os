"""Exercise the public commands from outside a checkout."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'


class BuildCLI(unittest.TestCase):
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
