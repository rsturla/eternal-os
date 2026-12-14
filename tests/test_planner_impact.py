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
    return dict(name=name, arch='x86_64', provides=[name], contract=[['PROVIDE', name, '8', '1']],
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
                           ('/usr/lib64/perl/CORE/config.h', 'incorporated'),
                           ('/usr/lib64/crt1.o', 'incorporated'), ('/usr/lib64/libx.so', 'abi'),
                           ('/usr/lib64/libx.so.1', 'abi'), ('/usr/bin/cc', 'tools'),
                           ('/usr/share/prog/generate.py', 'tools'), ('/usr/lib64/plugin/module.so.2', 'tools')]:
            with self.subTest(path=path):
                before, after = [surfaces([rpm('x', path, v)])['x'] for v in ('1', '2')]
                self.assertEqual({key for key in before if before[key] != after[key]}, {kind, 'full'})


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.state = helpers.fixture()
        self.arch = 'x86_64'
        self.state['arches'] = [self.arch]
        helpers.built(self.state, 'x', 'old-x')
        helpers.built(self.state, 'y', 'old-y')
        self.consumer = self.state['builds']['y']['targets'][self.arch]
        self.consumer.update(consumed=['x'], locked={'x': ['x']})

    def change(self, old, new):
        from planner.impact import remember
        for key, records in [('baseline_interfaces', old), ('interfaces', new)]:
            self.state[key]['x'][self.arch] = remember(self.state, 'x', records)
        return TX.next_packages(self.state).get('y', [])

    def test_shared_library_implementation_vs_abi_and_contract(self):
        path = '/usr/lib64/libx.so.1'
        before = rpm('x', path, 'code1', 'symbols')
        after = rpm('x', path, 'code2', 'symbols')
        self.consumer['requires'] = ['x']
        self.assertEqual(self.change([before], [after]), [])
        self.consumer.update(locked={}, consumed=[])
        self.assertIn('ABI', self.change([before], [rpm('x', path, 'code2', 'new')])[0])
        after['contract'].append(['REQUIRE', 'extra', '0', ''])
        self.assertIn('contract', self.change([before], [after])[0])
        self.assertIn('availability', self.change([before], [])[0])

    def test_only_locked_binary_contributes_tools_and_incorporated_files(self):
        for path, reason in [('/usr/bin/generator', 'build tool'), ('/usr/lib64/x.a', 'incorporated'),
                             ('/usr/include/x.h', 'incorporated')]:
            before, after = [rpm('x', path, v) for v in ('old', 'new')]
            self.consumer.update(consumed=['x'], locked={'x': ['x']})
            self.assertIn(reason, self.change([before], [after])[0])
            sibling = rpm('x-libs', '/usr/lib64/libx.so.1', 'stable')
            self.consumer['locked'] = {'x': ['x-libs']}
            self.assertEqual(self.change([before, sibling], [after, sibling]), [])
            self.consumer.update(consumed=[], locked={})
            self.assertEqual(self.change([before], [after]), [])

    def test_published_locks_rollback_policy_and_legacy_fallback(self):
        old, new = [rpm('x', '/usr/bin/cc', v) for v in ('old', 'new')]
        self.change([old], [new])
        build = self.state['builds']['y']
        build['view'] = {'x': dict(self.state['interfaces']['x'])}
        self.state['interfaces']['x'] = dict(self.state['baseline_interfaces']['x'])
        self.assertIn('build tool', TX.next_packages(self.state)['y'][0])
        del self.state['builds']['y']
        self.state['published'] = {'consumed': {'y': {self.arch: []}}, 'locked': {'y': {self.arch: {}}}}
        self.assertEqual(self.change([old], [new]), [])
        self.state['policy']['x'] = ['y']
        self.assertTrue(self.change([old], [new]))
        self.state['policy'].clear()
        del self.state['published']['locked']
        self.assertTrue(self.change([old], [new]))

    def test_future_build_rule_is_directional_and_scoped_to_tool_bytes(self):
        old, new = [rpm('x', '/usr/bin/ar', v) for v in ('v1', 'v2')]
        tool = lambda record: surfaces([record])['x']['tools']
        rule = dict(provider='x', rpm='x', arch=self.arch, before=tool(old), after=tool(new),
                    reason='Enable deterministic archive timestamps on future builds.')
        self.state['future_tools'] = TX.tool_transitions([rule], self.state['catalog'], TX.ARCHES)
        self.assertEqual(self.change([old], [new]), [])
        self.assertIn('build tool', self.change([new], [old])[0])
        self.assertIn('build tool', self.change([dict(old, arch='noarch')], [dict(new, arch='noarch')])[0])
        for field, other in [('arch', 'aarch64'), ('provider', 'other'), ('rpm', 'sibling')]:
            self.state['future_tools'] = [{**rule, field: other}]
            self.assertIn('build tool', self.change([old], [new])[0])
        self.state['future_tools'] = [rule]
        self.assertIn('build tool', self.change([old], [rpm('x', '/usr/bin/ar', 'v3')])[0])
        self.state['policy']['x'] = ['y']
        self.assertTrue(self.change([old], [new]))
        self.state['policy'].clear()
        del self.consumer['locked']
        self.assertTrue(self.change([old], [new]))

    def test_tool_transition_keeps_abi_contract_archive_and_portable_repairs(self):
        old, new = [rpm('x', '/usr/bin/ar', v) for v in ('v1', 'v2')]
        self.state['future_tools'] = [dict(provider='x', rpm='x', arch=self.arch, reason='timestamps',
                                           before=surfaces([old])['x']['tools'], after=surfaces([new])['x']['tools'])]
        for path, reason in [('/usr/include/x.h', 'incorporated'), ('/usr/lib64/libx.a', 'incorporated'),
                             ('/usr/lib64/libx.so.1', 'ABI')]:
            extra = rpm('x', path, 'changed')['payload']
            self.assertIn(reason, self.change([old], [dict(new, payload=new['payload'] + extra)])[0])
        self.assertIn('contract', self.change([old], [dict(new, contract=[])])[0])
        for record in (old, new):
            record['provides'].append('rpmx(tool:x)')
        self.assertIn('explicit build input', self.change([old], [new])[0])

    def test_transition_policy_requires_exact_evidence(self):
        rule = dict(provider='x', rpm='x', arch=self.arch, before='0' * 64, after='1' * 64, reason='timestamps')
        single = helpers.fixture()['catalog']
        del single['x']['targets']['aarch64']
        self.assertEqual(TX.tool_transitions([dict(rule, arch='aarch64')], single, TX.ARCHES), [])
        for changes in [dict(reason=' '), dict(arch='*'), dict(provider='missing'), dict(rpm='*'),
                        dict(before='*'), dict(after=rule['before']), dict(unexpected=True)]:
            with self.assertRaisesRegex(ValueError, 'tool transition'):
                TX.tool_transitions([{**rule, **changes}], self.state['catalog'], TX.ARCHES)
        for invalid in [None, {}, [rule, rule], [None], [{}]]:
            with self.assertRaisesRegex(ValueError, 'tool transition'):
                TX.tool_transitions(invalid, self.state['catalog'], TX.ARCHES)


class ReviewToolChanges(unittest.TestCase):
    def setUp(self):
        self.old, self.new = [dict(rpm('x', '/usr/bin/ar', v), source='x', arch='x86_64') for v in ('a', 'b')]

    def test_proposal_round_trips_through_policy_validation(self):
        import argparse
        import io
        import yaml
        with patch.object(TX, 'inspect_rpm', side_effect=[self.old, self.new]), \
                patch('sys.stdout', new_callable=io.StringIO) as output, \
                patch('sys.stderr', new_callable=io.StringIO) as diagnostics:
            TX.propose_tools(argparse.Namespace(before='v1', after='v2', reason='archive timestamps'))
        self.assertEqual(diagnostics.getvalue(), 'Changed: /usr/bin/ar\n')
        rule, = TX.tool_transitions(yaml.safe_load(output.getvalue())['$future-tools'],
                                    helpers.fixture()['catalog'], TX.ARCHES)
        self.assertEqual(rule['before'], surfaces([self.old])['x']['tools'])
        self.assertEqual(rule['after'], surfaces([self.new])['x']['tools'])

    def test_refuse_mixed_changes_or_mismatched_identity(self):
        for changes in [dict(source='other'), dict(arch='aarch64'), dict(name='other'), dict(contract=[]),
                        dict(provides=['rpmx(compiler)']), dict(payload=[]),
                        dict(payload=[['/usr/bin/ar', 'b', '0100644', 'X']])]:
            with self.assertRaises(ValueError):
                TX.compare_tools(self.old, {**self.new, **changes}, 'review')
        with self.assertRaisesRegex(ValueError, 'link changed at /usr/bin/ar'):
            TX.compare_tools(self.old, dict(self.new, payload=[['/usr/bin/ar', 'b', '0100755', 'other']]), 'review')
        for path in ('/usr/lib64/perl/CORE/config.h', '/usr/lib64/libx.a', '/usr/lib64/libx.so.1'):
            old, new = [dict(r, payload=r['payload'] + rpm('x', path, v)['payload'])
                        for r, v in [(self.old, 'a'), (self.new, 'b')]]
            with self.assertRaisesRegex(ValueError, 'tool-only'):
                TX.compare_tools(old, new, 'review')
