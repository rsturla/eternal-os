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
from eternal_build.adapters.repository import library_interface
from eternal_build.planner.impact import dynamic_interface, surfaces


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
        with patch('eternal_build.adapters.repository.subprocess.run', side_effect=FileNotFoundError):
            self.assertIsNone(library_interface(Path('libx.so')))
        with patch('eternal_build.adapters.repository.subprocess.run', return_value=subprocess.CompletedProcess(
                [], 0, stdout='partial', stderr='warning')), patch('eternal_build.adapters.repository.dynamic_interface') as parse:
            self.assertIsNone(library_interface(Path('libx.so')))
            parse.assert_not_called()
        for path in ('/usr/lib/libx.so', '/lib64/libx.so.1', '/usr/lib64/libx.so.2.1'):
            old, new = [rpm('x', path, code, 'symbols') for code in ('a', 'b')]
            self.assertEqual(surfaces([old])['x']['abi'], surfaces([new])['x']['abi'])
            for record in (old, new):
                del record['exports']
            self.assertNotEqual(surfaces([old])['x']['abi'], surfaces([new])['x']['abi'])

    def test_added_capability_and_unconstrained_version_do_not_break_consumers(self):
        from eternal_build.planner.impact import contract_changed
        record = rpm('x', '/usr/lib64/libx.so.1', 'code', 'abi')
        old = surfaces([record])['x']
        record['provides'].append('libx.so.1(API_2)')
        record['contract'].append(['PROVIDE', 'libx.so.1(API_2)', '0', ''])
        new = surfaces([record])['x']
        self.assertFalse(contract_changed(old, new, None))
        self.assertTrue(contract_changed(new, old, set()))
        record['contract'][0] = ['PROVIDE', 'x', '8', '2']
        updated = surfaces([record])['x']
        self.assertFalse(contract_changed(old, updated, set()))
        self.assertTrue(contract_changed(old, updated, {('x', '8', '1')}))
        self.assertTrue(contract_changed(old, updated, None))
        self.assertTrue(contract_changed(old, updated, {('x', '10', '1')}))
        self.assertTrue(contract_changed(old, updated, {('x', '12', '1-2')}))

    def test_rpm_accepts_compatible_updates_and_respects_epochs(self):
        from eternal_build.planner.impact import satisfies
        from unittest.mock import patch
        offers = {('x', '8', '2')}
        with patch('eternal_build.planner.impact.import_module', side_effect=ImportError):
            self.assertFalse(satisfies(('x', '12', '1'), offers))
        import importlib.util
        if importlib.util.find_spec('rpm') is None:
            self.skipTest('requires python3-rpm')
        self.assertTrue(satisfies(('x', '12', '1'), offers))
        self.assertTrue(satisfies(('x', '8', '2'), offers))
        self.assertFalse(satisfies(('x', '12', '1:1'), offers))
        self.assertFalse(satisfies(('x', '12', '1'), {('x', '0', '')}))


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
        from eternal_build.planner.impact import remember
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
        self.assertEqual(self.change([before], [after]), [])
        self.assertIn('availability', self.change([before], [])[0])

    def test_version_retention_needs_complete_consumer_requirements(self):
        before, after = [rpm('x', '/usr/bin/x', 'same') for _ in range(2)]
        after['contract'][0] = ['PROVIDE', 'x', '8', '2']
        user = rpm('y', '/usr/bin/y', 'app')
        user['contract'].append(['REQUIRE', 'x', '0', ''])
        sibling = rpm('y-libs', '/usr/lib64/liby.so.1', 'lib')
        records = surfaces([user, sibling])
        self.state['surfaces'] = {'old-y': records}
        self.assertEqual(self.change([before], [after]), [])

        after['contract'].append(['REQUIRE', 'extra', '0', ''])
        self.assertEqual(self.change([before], [after]), [])
        after['contract'].pop()
        records['y-libs']['clauses'].append(['REQUIRE', 'unrelated', '8', '1'])
        self.assertEqual(self.change([before], [after]), [])
        records['y-libs']['clauses'].append(['REQUIRE', 'x', '8', '1'])
        self.assertIn('contract', self.change([before], [after])[0])
        del records['y-libs']['clauses']
        self.assertIn('contract', self.change([before], [after])[0])

    def test_only_locked_binary_contributes_tools_and_incorporated_files(self):
        for path, reason in [('/usr/lib64/x.a', 'incorporated'),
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
        old, new = [rpm('x', '/usr/include/abi.h', v) for v in ('old', 'new')]
        self.change([old], [new])
        build = self.state['builds']['y']
        build['view'] = {'x': dict(self.state['interfaces']['x'])}
        self.state['interfaces']['x'] = dict(self.state['baseline_interfaces']['x'])
        self.assertIn('incorporated', TX.next_packages(self.state)['y'][0])
        del self.state['builds']['y']
        self.state['published'] = {'consumed': {'y': {self.arch: []}}, 'locked': {'y': {self.arch: {}}}}
        self.assertEqual(self.change([old], [new]), [])
        self.state['policy']['x'] = ['y']
        self.assertTrue(self.change([old], [new]))
        self.state['policy'].clear()
        del self.state['published']['locked']
        self.assertTrue(self.change([old], [new]))

    def test_routine_tool_updates_are_prospective_and_policy_still_wins(self):
        for path in ('/usr/bin/cc', '/usr/bin/ar', '/usr/bin/generator', '/usr/share/modules/tool.py'):
            old, new = [rpm('x', path, v) for v in ('old', 'new')]
            self.assertEqual(self.change([old], [new]), [])
            self.state['policy']['x'] = ['y']
            self.assertTrue(self.change([old], [new]))
            self.state['policy'].clear()
            for record in (old, new):
                record['provides'].append('rpmx(compiler)')
            self.assertIn('explicit build input', self.change([old], [new])[0])
        del self.consumer['locked']
        self.assertTrue(self.change([old], [new]))


class DirectionalCompatibility(unittest.TestCase):
    def test_symbol_loss_rebuilds_library_then_its_runtime_consumer(self):
        from eternal_build.adapters.repository import elf_report
        from eternal_build.evidence.elf import parse

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / 'api.map'
            script.write_text('API_1 { global: *; };')

            def library(name, major, symbol, dependency=None):
                file = f'lib{name}.so.{major}'
                flags = ['-shared', '-fPIC', f'-Wl,-soname,{file}', f'-Wl,--version-script={script}']
                code = f'int {symbol}(void) {{ return 1; }}'
                if dependency:
                    code = f'extern int {dependency}(void); int {symbol}(void) {{ return {dependency}(); }}'
                    flags.extend(['-L', root, '-l:libx.so.1'])
                subprocess.run(['cc', '-x', 'c', '-o', root / file, '-', *flags],
                               check=True, input=code, text=True)
                path = '/usr/lib64/' + file
                record = rpm(name, path, symbol, library_interface(root / file))
                record['objects'] = {path: parse(elf_report(root / file))}
                record['provides'].append(file)
                return surfaces([record])

            old_x = library('x', 1, 'foo')
            old_y = library('y', 1, 'run', 'foo')
            new_x = library('x', 1, 'bar')
            new_y = library('y', 2, 'run', 'bar')

        state = helpers.fixture()
        arch = 'x86_64'
        state['arches'] = [arch]
        state['surfaces'] = {'old-x': old_x, 'new-x': new_x, 'old-y': old_y, 'new-y': new_y}
        for name, provider in [('y', 'x'), ('z', 'y')]:
            state['catalog'][name]['targets'][arch].update(requires=[], build_requires=[])
            state['baseline'][arch].append(dict(source=name, name=name, provides=[f'lib{name}.so.1'],
                                                 requires=[f'lib{provider}.so.1']))
            state['baseline_interfaces'][name] = {arch: 'old-' + name}
            state['published'].setdefault('locked', {})[name] = {arch: {}}
        helpers.built(state, 'x', 'new-x')
        state['builds']['x']['targets'][arch]['rpms'] = [dict(source='x', name='x', provides=['libx.so.1'])]
        reasons = TX.next_packages(state)
        self.assertEqual(set(reasons), {'y'})
        self.assertIn('foo@API_1', reasons['y'][0])
        # RPM dependency filtering can leave only DT_NEEDED as a witness.
        state['baseline'][arch][0]['requires'] = []
        state['builds']['x']['targets'][arch]['rpms'][0]['provides'] = []
        self.assertEqual(TX.next_packages(state), reasons)
        helpers.built(state, 'y', 'new-y', state['interfaces'])
        state['builds']['y']['targets'][arch].update(locked={}, requires=['libx.so.1'])
        self.assertEqual(set(TX.next_packages(state)), {'z'})
        helpers.built(state, 'z', 'new-z', state['interfaces'])
        self.assertEqual(TX.next_packages(state), {})

    def test_versioned_symbol_removal_selects_its_user_only(self):
        from eternal_build.adapters.repository import elf_report
        from eternal_build.evidence.elf import parse
        from eternal_build.planner.impact import affected_inputs
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / 'api.map'
            script.write_text('API_1 { global: *; };')
            library = root / 'libx.so.1'
            path = '/usr/lib64/libx.so.1'

            def compile_object(output, text, *flags):
                subprocess.run(['cc', '-x', 'c', '-o', output, '-', *flags], check=True, input=text, text=True)
                return parse(elf_report(output))

            def provider(*names):
                obj = compile_object(library, ''.join(f'int {name}(void) {{ return 1; }}' for name in names),
                                     '-shared', '-fPIC', '-Wl,-soname,libx.so.1', f'-Wl,--version-script={script}')
                record = rpm('x', path, str(names), library_interface(library))
                record['objects'] = {path: obj}
                return surfaces([record])

            old = provider('foo', 'bar')
            users = {name: compile_object(root / name,
                     f'extern int {name}(void); int main(void) {{ return {name}() - 1; }}',
                     '-L', root, '-l:libx.so.1') for name in ('foo', 'bar')}
            added = provider('foo', 'bar', 'extra')
            def execute(name):
                return subprocess.run([root / name], env={'LD_LIBRARY_PATH': str(root), 'LC_ALL': 'C'},
                                      capture_output=True, text=True)

            self.assertEqual(execute('foo').returncode, 0)
            removed = provider('bar')
            broken = execute('foo')
            self.assertNotEqual(broken.returncode, 0)
            self.assertIn('foo', broken.stderr)
            self.assertEqual(execute('bar').returncode, 0)
            from eternal_build.evidence.elf import losses
            obj = old['x']['objects'][path]
            self.assertIsNone(losses(dict(obj, needed=['a', 'b']), dict(obj, needed=['b', 'a'])))
            self.assertIsNone(losses(dict(obj, needed=['a']), dict(obj, needed=[])))

            def changes(new, objects):
                return affected_inputs(old, new, {'x'}, {'x'}, objects)

            for name, user in users.items():
                self.assertIn(name + '@API_1', user['imports'])
                self.assertFalse(changes(added, {name: user}))
                self.assertEqual(bool(changes(removed, {name: user})), name == 'foo')
            reason, = changes(removed, {'app:/usr/bin/foo': users['foo']})
            self.assertIn('app:/usr/bin/foo', reason)
            self.assertIn('foo@API_1', reason)
            self.assertIn('libx.so.1', reason)
            self.assertTrue(changes(removed, None))
            self.assertTrue(changes(removed, {'bar': dict(users['bar'], dynamic=True)}))
            self.assertTrue(changes(removed, {'bar': dict(users['bar'], needed=[])}))
            self.assertFalse(changes(added, None))
            from eternal_build.planner.impact import verify_linkage
            self.assertEqual(users['foo']['required']['foo@API_1'], 'libx.so.1')
            state = {'arches': ['x86_64'], 'catalog': {'x': {}, 'consumer': {}},
                     'baseline_interfaces': {'x': {'x86_64': 'old'}, 'consumer': {'x86_64': 'user'}},
                     'interfaces': {'x': {'x86_64': 'new'}},
                     'surfaces': {'old': old, 'new': removed,
                                  'user': {'app': {'objects': {'/usr/bin/app': users['foo']}}}}}
            with self.assertRaisesRegex(ValueError, 'x86_64 app:/usr/bin/app.*foo@API_1'):
                verify_linkage(state)
            # A second provider with the same SONAME cannot lend the
            # missing symbol to the provider the loader actually selects.
            state['surfaces']['new']['alternative'] = old['x']
            with self.assertRaisesRegex(ValueError, 'foo@API_1'):
                verify_linkage(state)
            del state['surfaces']['new']['alternative']
            state['surfaces']['user']['app']['objects']['/usr/bin/app'] = users['bar']
            verify_linkage(state)
            state['surfaces']['new'] = {}
            with self.assertRaisesRegex(ValueError, 'removed library'):
                verify_linkage(state)
            # Only the consumer's intermediate view ever offered this DSO.
            state['builds'] = {'consumer': {'view': {'x': state['baseline_interfaces'].pop('x')}}}
            with self.assertRaisesRegex(ValueError, 'removed library'):
                verify_linkage(state)


class FinalCapabilities(unittest.TestCase):
    def test_retained_consumer_needs_replacement_provider(self):
        from eternal_build.planner.impact import verify_capabilities
        old = dict(source='x', name='old', provides=['feature'], requires=[])
        app = dict(source='app', name='consumer', provides=[], requires=['feature'])
        replacement = dict(old, name='replacement', provides=[])
        state = {'arches': ['x86_64'], 'baseline': {'x86_64': [old, app]},
                 'builds': {'x': {'targets': {'x86_64': {'rpms': [replacement]}}}}}
        with self.assertRaisesRegex(ValueError, 'x86_64 consumer.*feature'):
            verify_capabilities(state)
        replacement['provides'].append('feature')
        verify_capabilities(state)


class ReleaseInventory(unittest.TestCase):
    def test_installed_aliases_and_versioned_plugin_owners(self):
        from eternal_build.evidence.elf import verify_inventory
        lib = dict(target=['ELF64'], soname='libx.so.1.0', needed=[], imports=[], weak=[], required={},
                   executable=False, exports={'run@API': 'FUNC'})
        plugin = dict(lib, soname='', needed=['libx.so.1'], required={'run@API': 'libx.so.1'}, exports={})
        links = [['/usr/lib64/libx.so.1', '', '0120777', 'current'],
                 ['/usr/lib64/current', '', '0120777', '/usr/lib64/libx.so.1.0']]
        records = [dict(name='lib', objects={'/usr/lib64/libx.so.1.0': lib}, payload=[]),
                   dict(name='plugin', objects={'/plugin': plugin}, payload=links)]
        verify_inventory('x86_64', records)
        for target in ('missing', 'libx.so.1'):
            links[1][-1] = target
            with self.assertRaisesRegex(ValueError, 'missing library libx'):
                verify_inventory('x86_64', records)
        plugin.update(needed=[], required={'run@API': 'libx.so.1.0'})
        with self.assertRaisesRegex(ValueError, 'undeclared libx'):
            verify_inventory('x86_64', records)

    def test_final_inventory_checks_strong_imports_and_transitive_dependencies(self):
        from eternal_build.evidence.elf import verify_objects
        lib = dict(target=['ELF64'], soname='libx.so.1', needed=[], imports=[], weak=[], required={},
                   executable=False, exports={'run': 'FUNC'})
        wrapper = dict(lib, soname='libwrapper.so', needed=['libx.so.1'], exports={})
        app = dict(lib, soname='', needed=['libwrapper.so'], imports=['run', 'optional'], weak=['optional'],
                   executable=True, exports={})
        inventory = {'retained': app, 'wrapper': wrapper, 'provider': lib}
        verify_objects('x86_64', inventory)
        with self.assertRaisesRegex(ValueError, 'unresolved imports.*run'):
            verify_objects('x86_64', dict(inventory, other=dict(lib, exports={})))
        with self.assertRaisesRegex(ValueError, 'missing library libx'):
            verify_objects('x86_64', {'retained': app, 'wrapper': wrapper})
        with self.assertRaisesRegex(ValueError, 'missing run@API_1'):
            verify_objects('x86_64', dict(inventory, plugin=dict(wrapper, required={'run@API_1': 'libx.so.1'})))
