"""Consumer-specific changes, including real ELF files and legacy views."""

import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path

from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('transaction_tests', Path(__file__).with_name('test_build_transaction.py'))
helpers = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helpers)
TX = helpers.TX
from planner.repository import library_interface
from planner.impact import dynamic_interface, surfaces


def rpm(name, path, checksum, abi=None):
    return dict(name=name, provides=[name], contract=[['PROVIDE', name, '8', '1']],
                payload=[[path, checksum, '0100755', 'X']], exports={path: abi} if abi else {})


class InterfaceTests(unittest.TestCase):
    def test_real_elf_implementation_symbol_version_and_data_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def build(body='return 1;', symbol='run', version='API_1', size=8, soname='libx.so.1'):
                script = root / 'api.map'
                script.write_text(f'{version} {{ global: *; }};')
                library = root / 'libx.so.1'
                subprocess.run(['cc', '-x', 'c', '-shared', '-fPIC', '-o', library, '-',
                                f'-Wl,-soname,{soname}', f'-Wl,--version-script={script}'], check=True,
                               text=True, input=f'char data[{size}]; int {symbol}(void) {{ {body} }}')
                return library_interface(library)

            first = build()
            self.assertIsNotNone(first)
            self.assertEqual(first, build('return data[2] + 7;'))
            for change in [dict(symbol='other'), dict(version='API_2'), dict(size=12), dict(soname='libx.so.2')]:
                self.assertNotEqual(first, build(**change))
        self.assertIsNone(dynamic_interface('not an ELF report'))

    def test_unknown_reader_or_missing_exports_uses_content(self):
        with patch('planner.repository.subprocess.run', side_effect=FileNotFoundError):
            self.assertIsNone(library_interface(Path('libx.so')))
        with patch('planner.repository.subprocess.run', return_value=subprocess.CompletedProcess(
                [], 0, stdout='partial', stderr='warning')), patch('planner.repository.dynamic_interface') as parse:
            self.assertIsNone(library_interface(Path('libx.so')))
            parse.assert_not_called()
        for path in ('/usr/lib/libx.so', '/lib64/libx.so.1', '/usr/lib64/libx.so.2.1'):
            old, new = [rpm('x', path, code, 'symbols') for code in ('a', 'b')]
            self.assertEqual(surfaces([old])['x']['abi'], surfaces([new])['x']['abi'])
            for record in (old, new):
                del record['exports']
            self.assertNotEqual(surfaces([old])['x']['abi'], surfaces([new])['x']['abi'])

    def test_policy_includes_documentation_in_full_digest(self):
        old, new = [rpm('x', '/usr/share/doc/x/manual', v) for v in ('a', 'b')]
        self.assertEqual(surfaces([old]), surfaces([new]))
        self.assertNotEqual(surfaces([old], True)['x']['full'], surfaces([new], True)['x']['full'])

    def test_distinct_inputs_and_conservative_fallback(self):
        for path, kind in [('/usr/include/a.h', 'incorporated'), ('/usr/lib64/libx.a', 'incorporated'),
                           ('/usr/lib64/crt1.o', 'incorporated'), ('/usr/lib64/libx.so', 'abi'),
                           ('/usr/lib64/libx.so.1', 'abi'), ('/usr/bin/cc', 'tools'),
                           ('/usr/share/prog/generate.py', 'tools'), ('/usr/lib64/plugin/module.so.2', 'tools')]:
            with self.subTest(path=path):
                before, after = [surfaces([rpm('x', path, v)])['x'] for v in ('1', '2')]
                self.assertEqual({key for key in before if before[key] != after[key]}, {kind, 'full'})
