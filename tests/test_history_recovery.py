"""Migration of complete, independently audited legacy input receipts."""

from hashlib import sha256
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from xml.etree.ElementTree import fromstring

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from eternal_build.evidence import recovery as R


class Recovery(unittest.TestCase):
    def setUp(self):
        self.arch = 'x86_64'
        self.manifest = {'hashes': {'x': 'old'}}
        self.catalog = {'x': {'targets': {self.arch: {'sources': ['source-x']}}}}
        self.output = dict(name='x', source='source-x', evr=['0', '2', '1'], checksum='sha256:abc')
        self.sibling = dict(self.output, name='x-devel', checksum='sha256:def')
        self.entries = [self.output, self.sibling]
        self.root = fromstring('<repo><p><name>x</name><size package="8"/></p>'
                               '<p><name>x-devel</name><size package="15"/></p></repo>')
        rows = [('x', e['name'], e['source'], e['evr'], e['checksum'], e is self.output) for e in self.entries]
        pin = sha256(R.canonical(rows)).hexdigest()
        self.enterContext(patch.dict(R.INVENTORIES, {self.arch: pin}))
        self.enterContext(patch.object(R, 'MANIFEST', sha256(R.canonical(self.manifest)).hexdigest()))
        self.enterContext(patch.object(R, 'primary', return_value=self.root))
        self.download = self.enterContext(patch.object(R, 'baseline_rpm'))
        self.read = self.enterContext(patch.object(R.provenance, 'read'))
        self.item = dict(root='build', name='x-devel', arch='noarch', source='source-x-1-3.src.rpm',
                         checksum='sha512:' + '0' * 128)
        self.receipt = dict(schema=1, output='x', source='source-x-2-1.src.rpm',
                            arch=self.arch, roots_complete=True, inputs=[self.item])
        self.read.return_value = self.receipt

    def recover(self):
        return R.recover(self.manifest, self.catalog, {self.arch: self.entries}, Path('.'))

    def test_historical_evr_and_duplicate_roles(self):
        self.receipt['inputs'].append(dict(self.item, root='sysroot'))
        self.entries.reverse()
        self.assertEqual(self.recover(), {'x': {self.arch: {'x': ['x-devel']}}})
        self.download.assert_called_once()
        self.assertEqual(self.download.call_args.args[0], self.output)

    def test_only_audited_generation_and_siblings_can_supply_receipts(self):
        with patch.dict(self.manifest, {'commit': 'different'}):
            self.assertEqual(self.recover(), {})
        with patch.dict(self.sibling, {'checksum': 'sha256:replacement'}):
            self.assertEqual(self.recover(), {})
        with patch.dict(self.catalog, {'second': self.catalog['x']}):
            self.assertEqual(self.recover(), {})
        self.entries.pop()
        self.assertEqual(self.recover(), {})
        self.download.assert_not_called()

    def test_missing_or_inconsistent_evidence_never_becomes_an_empty_lock(self):
        for invalid in [None, {}, dict(self.receipt, inputs=[]), dict(self.receipt, roots_complete=False),
                        dict(self.receipt, output='y'), dict(self.receipt, arch='aarch64'),
                        dict(self.receipt, source='source-x-2-2.src.rpm'), dict(self.receipt, schema=2)]:
            self.read.return_value = invalid
            self.assertEqual(self.recover(), {})
        self.read.return_value = self.receipt
        for key, value in [('source', 'another-1-1.src.rpm'), ('checksum', None), ('name', 'missing'),
                           ('arch', 'aarch64'), ('root', 'unknown')]:
            with self.subTest(key=key), patch.dict(self.item, {key: value}):
                self.assertEqual(self.recover(), {})

    def test_integrity_failure_aborts_recovery(self):
        self.download.side_effect = ValueError('checksum mismatch')
        with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
            self.recover()

    def test_receipt_reader_failure_aborts_recovery(self):
        self.read.side_effect = subprocess.CalledProcessError(1, ['rpmx', 'provenance'])
        with self.assertRaises(subprocess.CalledProcessError):
            self.recover()
