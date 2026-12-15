#!/usr/bin/env python3
"""Run standalone package acceptance and require complete passing evidence."""

import argparse
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys


def test_identity(cell, test):
    return cell, test.get('output') or '', test['name']


def check_report(report, expected, arch):
    if (not isinstance(report, dict) or report.get('document') != 'rpmx-run-report'
            or type(report.get('version')) is not int or report['version'] != 1
            or report.get('operation') != 'accept' or report.get('outcome') != 'passed'
            or report.get('acceptance') != 'completed'):
        raise ValueError('incomplete acceptance report')
    actual = []
    for test in report['tests']:
        if test['status'] != 'passed' or test['target_arch'] != arch or test['execution_arch'] != arch:
            raise ValueError(f"{test['name']} did not pass natively on {arch}")
        actual.append(test_identity(test['cell_id'], test))
    if sorted(actual) != sorted(expected):
        raise ValueError(f'expected {expected}, received {actual}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recipe", type=Path)
    parser.add_argument("--install-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--arch", required=True)
    parser.add_argument("--test-profile", type=Path,
                        default=Path(__file__).resolve().parents[1] / "profiles/eternal.profile.yaml",
                        help="Runtime repository policy (default: profiles/eternal.profile.yaml)")
    parser.add_argument("--runner", default="auto")
    parser.add_argument("--build-release")
    parser.add_argument("--include-optional-tests", action="store_true",
                        help="Also require optional installed-package tests")
    args = parser.parse_args()
    rpmx = os.environ.get("RPMX", "rpmx")
    args.output.mkdir(parents=True, exist_ok=True)
    result = args.output / "results.json"
    result.unlink(missing_ok=True)
    (args.output / "junit.xml").unlink(missing_ok=True)
    evidence = args.output / "run"
    if evidence.exists():
        shutil.rmtree(evidence)
    plan_command = [rpmx, "plan", str(args.recipe), "--arch", args.arch, "--json"]
    if args.build_release:
        plan_command.extend(["--build-release", args.build_release])
    planned = subprocess.check_output(plan_command, text=True)
    (args.output / "plan.json").write_text(planned)
    plan = json.loads(planned)["plan"]
    expected = [test_identity(cell['id'], test) for cell in plan['cells'] for test in cell['tests']
                if args.include_optional_tests or not test.get('optional')]
    if not expected:
        print(f"acceptance not requested: {args.recipe} has no selected package tests", file=sys.stderr)
        return
    command = [rpmx, "test", str(args.recipe), "--install-dir", str(args.install_dir),
               "--arch", args.arch, "--runner", args.runner,
               "--test-output", str(evidence),
               "--junit", str(args.output / "junit.xml"), "--json"]
    if args.include_optional_tests:
        command.append("--include-optional-tests")
    if args.test_profile:
        command.extend(["--test-profile", str(args.test_profile)])
    if args.build_release:
        command.extend(["--build-release", args.build_release])
    with result.open("w") as stdout, (args.output / "run.log").open("w") as stderr:
        completed = subprocess.run(command, stdout=stdout, stderr=stderr)
    report = {}
    try:
        report = json.loads(result.read_text())
        check_report(report, expected, args.arch)
        complete = True
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"invalid acceptance report {result}: {error}", file=sys.stderr)
        complete = False
    if completed.returncode or not complete:
        # Raw report includes setup failures even when no command log exists.
        try:
            for diagnostic in [report.get("primary"), *report.get("secondary", [])]:
                if diagnostic:
                    print(f"{diagnostic['code']}: {diagnostic['message']}", file=sys.stderr)
            for case in report.get("tests", []):
                if case.get("status") != "passed":
                    print(f"{case.get('name')}: {case.get('status')}: {case.get('reason') or case.get('primary')}", file=sys.stderr)
        except (AttributeError, TypeError, KeyError):
            print(result.read_text(), file=sys.stderr)
        print((args.output / "run.log").read_text(), file=sys.stderr)
        raise SystemExit(completed.returncode or 1)
    print(f"==> acceptance evidence {args.output}", file=sys.stderr)


if __name__ == "__main__":
    main()
