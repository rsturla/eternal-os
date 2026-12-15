"""Acceptance must be complete before artifacts become validated inputs."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class AcceptanceGate(unittest.TestCase):
    def test_no_declared_acceptance_retains_plan_without_claiming_a_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rpmx = root / "rpmx"
            rpmx.write_text('''#!/usr/bin/env python3
import json, sys
assert sys.argv[1] == 'plan', 'a source-only recipe must not invoke standalone tests'
print(json.dumps({'plan': {'cells': [{'tests': []}]}}))
''')
            rpmx.chmod(0o755)
            output = root / "reports"
            output.mkdir()
            (output / "results.json").write_text('{"outcome": "passed"}')
            result = subprocess.run([
                str(ROOT / "scripts/accept-rpms.py"), "recipe.yaml",
                "--install-dir", "rpms", "--output", str(output), "--arch", "x86_64",
            ], env=dict(os.environ, RPMX=str(rpmx)), capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("acceptance not requested", result.stderr)
            self.assertTrue((output / "plan.json").is_file())
            self.assertFalse((output / "results.json").exists())

    def test_runtime_profile_is_default_and_explicit_profile_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            recipe = root / "package.yaml"
            recipe.write_text("build:\n  root:\n    profile: bootstrap.profile.yaml\n")
            (root / "bootstrap.profile.yaml").write_text(
                "repositories:\n  - id: eternal\n    exclude: [eternal-baselayout]\n")
            private = root / "private.profile.yaml"
            private.write_text("repositories:\n  - id: python-local\n")
            rpmx = root / "rpmx"
            rpmx.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if args[0] == 'plan':
    print(json.dumps({'plan': {'cells': [{'id':'', 'tests': [{'name':'smoke'}]}]}}))
else:
    # Omitting the explicit profile would inherit the recipe's bootstrap policy.
    assert '--test-profile' in args, 'runtime profile must override build exclusions'
    selected = Path(args[args.index('--test-profile') + 1]).resolve()
    assert selected == Path(os.environ['EXPECTED_PROFILE']).resolve(), selected
    assert selected.is_file(), selected
    Path(args[args.index('--junit') + 1]).write_text('<testsuite/>')
    print(json.dumps({'document':'rpmx-run-report', 'version':1, 'operation':'accept', 'outcome':'passed',
                      'acceptance':'completed', 'tests':[{'status':'passed', 'cell_id':'', 'name':'smoke',
                                                         'target_arch':'x86_64', 'execution_arch':'x86_64'}]}))
''')
            rpmx.chmod(0o755)
            for profile in (None, private):
                with self.subTest(profile=profile):
                    expected = profile or ROOT / "profiles/eternal.profile.yaml"
                    command = [str(ROOT / "scripts/accept-rpms.py"), str(recipe),
                               "--install-dir", "rpms", "--output", str(root / "reports"),
                               "--arch", "x86_64"]
                    if profile:
                        command.extend(["--test-profile", str(profile)])
                    result = subprocess.run(command, env=dict(os.environ, RPMX=str(rpmx),
                                            EXPECTED_PROFILE=str(expected)), capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_optional_cases_are_required_only_when_requested(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rpmx = root / "rpmx"
            rpmx.write_text('''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
if args[0] == 'plan':
    tests = [{'optional': True}] if os.environ['ONLY_OPTIONAL'] == '1' else [{}, {'optional': True}]
    for index, test in enumerate(tests):
        test['name'] = str(index)
    print(json.dumps({'plan': {'cells': [{'id':'', 'tests': tests}]}}))
else:
    assert os.environ['ONLY_OPTIONAL'] != '1', 'unselected optional cases must not run'
    assert ('--include-optional-tests' in args) == (os.environ['INCLUDE_OPTIONAL'] == '1')
    cases = json.loads(os.environ['CASES'])
    for index, case in enumerate(cases):
        case.update(name=str(index), cell_id='', target_arch='x86_64', execution_arch='x86_64')
    print(json.dumps({'document': 'rpmx-run-report', 'version': 1, 'operation':'accept', 'outcome': 'passed',
                      'acceptance': 'completed', 'tests': cases}))
''')
            rpmx.chmod(0o755)
            cases = [
                (False, False, [{"status": "passed"}], True),
                (True, False, [{"status": "passed"}, {"status": "passed"}], True),
                (True, False, [{"status": "passed"}], False),
                (True, False, [{"status": "passed"}, {"status": "skipped"}], False),
                (False, True, [], True),
            ]
            for include, only_optional, reported, succeeds in cases:
                with self.subTest(include=include, only_optional=only_optional, reported=reported):
                    output = root / "reports"
                    command = [str(ROOT / "scripts/accept-rpms.py"), "recipe.yaml",
                               "--install-dir", "rpms", "--output", str(output), "--arch", "x86_64"]
                    if include:
                        command.append("--include-optional-tests")
                    env = dict(os.environ, RPMX=str(rpmx), INCLUDE_OPTIONAL=str(int(include)),
                               ONLY_OPTIONAL=str(int(only_optional)), CASES=json.dumps(reported))
                    result = subprocess.run(command, env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode == 0, succeeds, result.stdout + result.stderr)
                    if only_optional:
                        self.assertIn("acceptance not requested", result.stderr)
                        self.assertFalse((output / "results.json").exists())

    def test_complete_report_required_even_when_process_succeeds(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rpmx = root / "rpmx"
            rpmx.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if args[0] == 'plan':
    print(json.dumps({'plan': {'cells': [{'id':'py=3', 'tests': [
        {'name':'smoke', 'output':output} for output in ('lib', 'app')]}]}}))
else:
    assert '--install-dir' in args and '--test-profile' in args
    assert '--root-lock' not in args
    assert '--root' not in args
    Path(args[args.index('--junit') + 1]).write_text('<testsuite/>')
    print(os.environ['REPORT'])
''')
            rpmx.chmod(0o755)
            first, second = [dict(status="passed", name="smoke", output=output, cell_id="py=3",
                                  target_arch="x86_64", execution_arch="x86_64") for output in ("lib", "app")]
            base = {"document": "rpmx-run-report", "version": 1, "outcome": "passed",
                    "operation": "accept", "acceptance": "completed", "tests": [second, first]}
            cases = [("complete", base, True),
                     ("missing case", dict(base, tests=[first]), False),
                     ("duplicate", dict(base, tests=[first, first]), False),
                     ("wrong operation", dict(base, operation="build"), False),
                     ("invalid version", dict(base, version=True), False),
                     ("running", dict(base, acceptance="running"), False),
                     ("incomplete", dict(base, outcome="incomplete"), False)]
            for key, value in [("cell_id", "py=2"), ("name", "other"), ("status", "skipped"),
                               ("status", "not-run"), ("target_arch", "aarch64"), ("execution_arch", "aarch64")]:
                cases.append((key, dict(base, tests=[first, dict(second, **{key: value})]), False))
            for name, report, expected in cases:
                with self.subTest(name=name):
                    output = root / "reports"
                    stale = output / "run/old/artifact"
                    stale.parent.mkdir(parents=True, exist_ok=True)
                    stale.write_text("previous success")
                    result = subprocess.run([
                        str(ROOT / "scripts/accept-rpms.py"), "recipe.yaml",
                        "--install-dir", "rpms", "--output", str(output),
                        "--arch", "x86_64", "--test-profile", "profile.yaml",
                    ], env=dict(os.environ, RPMX=str(rpmx), REPORT=json.dumps(report)),
                        capture_output=True, text=True)
                    self.assertEqual(result.returncode == 0, expected, result.stdout + result.stderr)
                    self.assertEqual(json.loads((output / "results.json").read_text()), report)
                    self.assertFalse(stale.exists())


if __name__ == "__main__":
    unittest.main()
