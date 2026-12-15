"""Compare native installed-package results with the source worker's test plan."""

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from eternal_build.evidence import test_roots

Case = tuple[str, str, str]


def case_id(cell: str, test: dict) -> Case:
    name = test['name']
    # rpmx omits output in the plan and reports null for a recipe-wide test.
    output = test.get('output')
    if output is None:
        output = ''
    if not isinstance(cell, str) or not isinstance(output, str) or not isinstance(name, str) or not name:
        raise ValueError('invalid acceptance case identity')
    return cell, output, name


def selection(plan: dict, include_optional: bool = False) -> dict[str, Any]:
    definitions = {}
    for cell in plan['cells']:
        for test in cell['tests']:
            if not include_optional and test.get('optional', False):
                continue
            key = case_id(cell['id'], test)
            if key in definitions:
                raise ValueError(f'duplicate planned acceptance case {key}')
            definitions[key] = test
    ordered = sorted(definitions)
    encoded = json.dumps([definitions[key] for key in ordered], sort_keys=True, separators=(',', ':'))
    return {'cases': [list(key) for key in ordered], 'sha256': hashlib.sha256(encoded.encode()).hexdigest()}


def check_report(report: dict, expected: dict, arch: str) -> None:
    if (not isinstance(report, dict) or report.get('document') != 'rpmx-run-report'
            or type(report.get('version')) is not int or report['version'] != 1
            or report.get('operation') != 'accept' or report.get('outcome') != 'passed'
            or report.get('acceptance') != 'completed' or not isinstance(report.get('tests'), list)):
        raise ValueError('incomplete acceptance report')
    check_cases(report['tests'], expected, arch)


def check_cases(tests: list, expected: dict, arch: str) -> None:
    actual = []
    for test in tests:
        key = case_id(test['cell_id'], test)
        if test['status'] != 'passed' or test['target_arch'] != arch or test['execution_arch'] != arch:
            raise ValueError(f'acceptance case {key} did not pass natively on {arch}')
        actual.append(list(key))
    if sorted(actual) != expected['cases']:
        raise ValueError(f"expected acceptance cases {expected['cases']}, received {actual}")


def receipt(directory: Path, expected: dict, arch: str) -> dict:
    """Recheck raw worker output at export before dropping verbose test logs."""
    plan = json.loads((directory / 'plan.json').read_text())['plan']
    if selection(plan) != expected:
        raise ValueError('acceptance definitions differ from the source plan')
    results = directory / 'results.json'
    if not expected['cases']:
        if results.exists():
            raise ValueError('unexpected acceptance report')
        return {}
    raw = results.read_bytes()
    report = json.loads(raw)
    check_report(report, expected, arch)
    fields = ('cell_id', 'output', 'name', 'status', 'execution_arch', 'target_arch')
    return {'plan': expected['sha256'], 'report': hashlib.sha256(raw).hexdigest(),
            'roots': test_roots.collect(directory, report, arch),
            'tests': [{field: case.get(field) for field in fields} for case in report['tests']]}


def verify(record: dict, expected: dict, arch: str, subjects: list[Path]) -> None:
    required = bool(expected['cases'])
    if record['acceptance'] != ('passed' if required else 'not-required'):
        raise ValueError(f'package acceptance did not pass for {arch}')
    evidence = record.get('acceptance_evidence')
    if not required and evidence == {}:
        return
    if (not required or not isinstance(evidence, dict) or evidence.get('plan') != expected['sha256']
            or not re.fullmatch('[0-9a-f]{64}', evidence.get('report', ''))
            or not isinstance(evidence.get('tests'), list)):
        raise ValueError(f'invalid acceptance evidence for {arch}')
    check_cases(evidence['tests'], expected, arch)
    test_roots.verify(evidence.get('roots', []), arch, subjects)


def resolved_inputs(evidence: dict) -> list[dict]:
    """Compare installed inputs across attempts without runner paths or run IDs."""
    def canonical(item):
        return json.dumps(item, sort_keys=True)

    roots = [{'builders': root['builders'], 'packages': sorted(root['packages'], key=canonical)}
             for root in evidence.get('roots', [])]
    return sorted(roots, key=canonical)


def replay_digest(record: dict) -> str:
    """Compare verified reruns without hashing per-attempt logs and timestamps."""
    evidence = record['acceptance_evidence']
    if (record['acceptance'] != 'passed' or not evidence['roots'] or not evidence['tests']
            or not re.fullmatch('[0-9a-f]{64}', evidence['report'])):
        raise ValueError('incomplete replay evidence')
    stable = {**record, 'acceptance_evidence': {
        'plan': evidence['plan'], 'tests': evidence['tests'], 'roots': resolved_inputs(evidence),
    }}
    encoded = json.dumps(stable, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(encoded.encode()).hexdigest()
