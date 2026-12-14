"""Check native test selection and result reporting without invoking rpmx."""

import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import run_build_waves as runner
else:
    import run_build_waves as runner


class Runner(unittest.TestCase):
    def test_invalid_worker_count_and_empty_suite_fail_before_setup(self):
        with patch.dict(os.environ, RUN_RPM_INTEGRATION='1'), contextlib.redirect_stderr(io.StringIO()), \
                patch.object(runner.Native, 'setUpClass') as setup:
            for jobs in ('0', '5'):
                with self.assertRaises(SystemExit):
                    runner.main(['--jobs', jobs])
            with patch.object(unittest.defaultTestLoader, 'getTestCaseNames', return_value=[]):
                with self.assertRaises(SystemExit):
                    runner.main([])
            setup.assert_not_called()

    def test_each_scenario_has_a_private_cache_and_skips_are_failures(self):
        paths = []

        class Example(unittest.TestCase):
            def setUp(self):
                self.assertEqual(str(self.cache), os.environ['RPMX_CACHE'])
                self.assertFalse(self.cache.exists())
                self.cache.mkdir()
                paths.append(self.cache)

            def test_ok(self):
                pass

            def test_failure(self):
                self.fail('deliberate failure')

            def test_skip(self):
                self.skipTest('deliberate skip')

        with tempfile.TemporaryDirectory() as directory, patch.object(runner, 'Native', Example), patch.dict(os.environ):
            root = Path(directory)
            state = root / 'baseline/.work/transaction/state.json'
            state.parent.mkdir(parents=True)
            state.write_text('{}')
            for name in ('test_ok', 'test_failure', 'test_skip'):
                passed, _, details = runner.scenario(name, root, 'arch', 'rpmx', 'tools')
                self.assertEqual(passed, name == 'test_ok', details)
                self.assertFalse(paths[-1].exists())
            self.assertEqual(len(set(paths)), 3)
