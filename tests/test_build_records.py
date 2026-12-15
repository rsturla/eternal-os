"""Check how provider, test and receipt changes affect replay evidence."""

from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.evidence.records import fingerprint, partition, verify_receipt


ARCH = 'x86_64'


def fixture():
    package = {'name': 'compiler', 'evr': '1-1', 'srpm': 'compiler-1-1.src.rpm',
               'checksum': 'sha512:' + 'a' * 128}
    root = {'document': 'rpmx-root-lock', 'version': 2, 'packages': {ARCH: [package]},
            'builder': {role: {'digest': 'sha256:' + 'b' * 64} for role in ('installer', 'resolver')},
            'closure_digest': 'local', 'repositories': [{'id': 'eternal', 'baseurl': 'file:///one'}]}
    return {'document': 'rpmx-build-inputs', 'target': ARCH, 'version': 1,
            'recipe': 'sha512:' + 'c' * 128, 'payloads': [package['checksum']],
            'inputs': {'root': root, 'tests': {}, 'sysroot': None, 'cross': None}}


class Records(unittest.TestCase):
    def test_relocation_and_test_roots(self):
        lock = fixture()
        build, tests = partition(lock, ARCH)
        root = lock['inputs']['root']
        root['closure_digest'] = 'other'
        root['repositories'][0]['baseurl'] = 'file:///two'
        self.assertEqual(partition(lock, ARCH), (build, tests))
        test = deepcopy(root)
        checksum = 'sha512:' + 'd' * 128
        test['packages'][ARCH][0]['checksum'] = checksum
        lock['payloads'].append(checksum)
        lock['inputs']['tests']['unit'] = test
        changed, new_tests = partition(lock, ARCH)
        self.assertEqual(fingerprint(build), fingerprint(changed))
        self.assertNotEqual(fingerprint(tests), fingerprint(new_tests))

    def test_provider_at_same_version_and_builder_changes(self):
        lock = fixture()
        build, _ = partition(lock, ARCH)
        root = lock['inputs']['root']
        checksum = 'sha512:' + 'd' * 128
        root['packages'][ARCH][0]['checksum'] = checksum
        with self.assertRaisesRegex(ValueError, 'inventory'):
            partition(lock, ARCH)
        lock['payloads'] = [checksum]
        changed, _ = partition(lock, ARCH)
        self.assertNotEqual(fingerprint(changed), fingerprint(build))
        root['builder']['installer']['digest'] = 'sha256:' + 'e' * 64
        self.assertNotEqual(fingerprint(changed), fingerprint(partition(lock, ARCH)[0]))

    def test_unknown_schema_or_missing_lock(self):
        for version in (True, 2):
            with self.assertRaises(ValueError):
                partition(dict(fixture(), version=version), ARCH)
        lock = fixture()
        del lock['inputs']['root']
        with self.assertRaises(ValueError):
            partition(lock, ARCH)

    def test_provider_identity_is_bound_to_role_and_output(self):
        inputs, _ = partition(fixture(), ARCH)
        rpm = {'name': 'app', 'arch': ARCH}
        sources = {'app.src.rpm': 'a' * 64}
        receipt = {'schema': 1, 'roots_complete': True, 'output': 'app', 'arch': ARCH,
                   'source': 'app.src.rpm', 'inputs': [{'name': 'compiler', 'evr': '1-1',
                   'arch': ARCH, 'root': 'build', 'source': 'compiler-1-1.src.rpm',
                   'checksum': 'sha512:' + 'a' * 128}]}
        verify_receipt(receipt, rpm, sources, inputs)
        for field, value in [('output', 'another'), ('schema', True), ('roots_complete', False)]:
            with self.assertRaises(ValueError):
                verify_receipt({**receipt, field: value}, rpm, sources, inputs)
        for key in receipt['inputs'][0]:
            changed = deepcopy(receipt)
            changed['inputs'][0][key] = 'other'
            with self.assertRaises(ValueError):
                verify_receipt(changed, rpm, sources, inputs)
