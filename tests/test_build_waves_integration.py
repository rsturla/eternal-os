"""Real RPMs and roots. Opt in with RUN_RPM_INTEGRATION=1; no build mocks."""

import fcntl
import hashlib
import importlib
import sys
from unittest.mock import patch
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
import time
import unittest

import yaml

if __package__:
    from . import abi_replay, batch_fixture, wave_fixture
else:
    import abi_replay
    import batch_fixture
    import wave_fixture

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/build-waves'
PACKAGES = ['wave-a', 'wave-b', 'wave-c', 'wave-d']


def load(project, name):
    # Each fixture has its own checkout, recipe catalog and production inputs.
    modules = {'build-waves': 'execution', 'build-transaction': 'transaction',
               'transaction-artifacts': 'publication', 'acceptance-inputs': 'acceptance_inputs',
               'shadow': 'shadow', 'native-batch': 'native_batch'}
    with patch.dict(sys.modules), patch.object(sys, 'path', [str(project / 'scripts'), *sys.path]):
        for key in list(sys.modules):
            if key == 'eternal_build' or key.startswith('eternal_build.'):
                del sys.modules[key]
        service = importlib.import_module('eternal_build.services.' + modules[name])
        if not Path(service.__file__).resolve().is_relative_to(project.resolve()):
            raise AssertionError(f'fixture loaded an external service: {service.__file__}')
        return service


def command(project, *arguments, success=True):
    """Keep command evidence even when a native build or assertion fails."""
    arguments = list(map(str, arguments))
    with (project / 'commands.log').open('a') as log:
        log.write(json.dumps(arguments) + '\n')
        log.flush()
        result = subprocess.run(arguments, cwd=project, stdout=log, stderr=log, timeout=1800)
    if success and result.returncode:
        raise AssertionError((project / 'commands.log').read_text()[-12000:])
    return result


def copy_builds(source, destination):
    """Carry forward the build artifacts without prior acceptance evidence."""
    for path in source.iterdir():
        if path.name.startswith(('source-w', 'binary-w')):
            shutil.copytree(path, destination / path.name)


@unittest.skipUnless(os.environ.get('RUN_RPM_INTEGRATION') == '1', 'set RUN_RPM_INTEGRATION=1 for real RPM builds')
class BuildWavesIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.arch = platform.machine()
        if cls.arch not in ('x86_64', 'aarch64'):
            raise RuntimeError('native x86_64 or aarch64 host required')
        cls.rpmx = os.environ.get('RPMX', 'rpmx')
        for tool in (cls.rpmx, 'rpm', 'rpm2archive', 'readelf', 'podman', 'bwrap', 'createrepo_c', 'mergerepo_c', 'modifyrepo_c', 'git'):
            if not shutil.which(tool):
                raise RuntimeError(f'integration test requires {tool}')
        output = os.environ.get('RPM_WAVE_TEST_OUTPUT')
        if output:
            cls.root = Path(output).resolve()
            cls.root.mkdir(parents=True, exist_ok=True)
        else:
            temporary = tempfile.TemporaryDirectory(prefix='rpm-wave-test-')
            cls.addClassCleanup(temporary.cleanup)
            cls.root = Path(temporary.name)
        cls.cache = cls.root / 'cache/cas'
        cls.empty = cls.root / 'empty'
        (cls.empty / 'pool').mkdir(parents=True)
        (cls.empty / 'rolling' / cls.arch).mkdir(parents=True)
        cls.tools = os.environ.get('RPM_WAVE_TOOLS')
        cls.storage = Path(os.environ.get('RPM_WAVE_CACHE', cls.root / 'fixture-cache')).resolve() / cls.arch
        # A second local invocation must not replace the live tool mirror.
        cls.storage.mkdir(parents=True, exist_ok=True)
        lock = cls.enterClassContext((cls.storage / 'fixture.lock').open('a'))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        probe = cls.project('tools')
        command(probe, 'createrepo_c', '--outputdir', cls.empty / 'rolling' / cls.arch, cls.empty / 'pool')
        cls.tools = wave_fixture.tools(probe, load(probe, 'build-transaction').recipe_inputs.resolve,
                                       cls.arch, cls.rpmx, cls.empty, cls.storage)
        project = cls.project('baseline')
        waves = load(project, 'build-waves')
        planner = load(project, 'build-transaction')
        state = project / '.work/transaction/state.json'
        artifacts = project / '.work/artifacts'
        key = wave_fixture.identity(project, cls.arch, cls.rpmx, PACKAGES)
        seed = cls.storage / 'seed'
        hit = wave_fixture.restore(seed, project / '.work', key, planner.load_state)
        if not hit:
            cls.initialise(project, cls.empty, PACKAGES, release=wave_fixture.BASELINE_RELEASE)
            # Seed the published baseline through the real shared-SRPM build path.
            for package in PACKAGES:
                if json.loads(state.read_text())['pending'] != [package]:
                    raise AssertionError('baseline dependency order changed')
                waves.LocalExecutor(artifacts, cls.cache, cls.rpmx).build_wave(state)
                cls.advance(planner, state, artifacts)
        cls.published = cls.root / 'published'
        planner.view(planner.Export(state=state, artifacts=artifacts, rpmx=cls.rpmx,
                                    output=cls.published / 'rolling'))
        cls.baseline = json.loads(state.read_text())
        if cls.baseline['pending'] or sorted(cls.baseline['builds']) != PACKAGES:
            raise AssertionError('incomplete native baseline')
        if not hit:
            wave_fixture.save(seed, project / '.work', key)
        print('Native baseline:', 'restored' if hit else 'built', flush=True)
        cls.baseline_project = project

    @classmethod
    def advance(cls, planner, state, artifacts):
        planner.advance(planner.Advance(state=state, artifacts=artifacts, cache=cls.cache, rpmx=cls.rpmx))

    @classmethod
    def project(cls, name, *, chain=True):
        project = cls.root / name
        project.mkdir()
        shutil.copytree(ROOT / 'scripts', project / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copy2(ROOT / '.rpmx-revision', project)
        (project / '.gitignore').write_text('.work/\ncommands.log\n__pycache__/\n')
        (project / 'rpmx-defaults.yaml').write_text('schema: 1\npackage:\n  source-date-epoch: 1704067200\n')
        (project / 'rebuild-policy.yaml').write_text('{}\n')
        (project / 'rebuild-requirements.yaml').write_text('schema: 1\nrequirements: []\n')
        profile = yaml.safe_load((FIXTURE / 'profile.yaml').read_text())
        profile['archs'] = [cls.arch]
        if mirror := cls.tools:
            profile['repositories'][1]['baseurl'] = Path(mirror).resolve().as_uri() + '/$basearch'
        (project / 'profiles').mkdir()
        for filename in ('bootstrap.profile.yaml', 'eternal.profile.yaml'):
            (project / 'profiles' / filename).write_text(yaml.safe_dump(profile, sort_keys=False))
        for index, package in enumerate(PACKAGES if chain else []):
            letter = package[-1]
            parent = project / 'packages' / package
            (parent / 'files').mkdir(parents=True)
            shutil.copy2(FIXTURE / 'main.c', parent / 'files')
            marker = ('#define INPUT_MARKER "old"\n' if index == 0 else
                      f'#include <{PACKAGES[index - 1]}.h>\n#define INPUT_MARKER WAVE_{PACKAGES[index - 1][-1].upper()}\n')
            (parent / 'files/marker.h').write_text(marker)
            shutil.copy2(ROOT / 'LICENSE', parent / 'files/LICENSE')
            pipeline = f'''install -d "$STAGE/usr/bin" "$STAGE/usr/include" "$STAGE/usr/lib64" "$STAGE/usr/share/licenses/{package}"
gcc -static -DSUFFIX='"/{letter}"' main.c -o "$STAGE/usr/bin/{package}"
gcc -c -DSUFFIX='"/{letter}"' main.c -o marker.o
ar rcsU "$STAGE/usr/lib64/lib{package}.a" marker.o
marker=$("$STAGE/usr/bin/{package}")
printf '#define WAVE_{letter.upper()} "%s"\\n' "$marker" > "$STAGE/usr/include/{package}.h"
install -m 0644 LICENSE "$STAGE/usr/share/licenses/{package}/LICENSE"
'''
            expected = 'new/' + '/'.join('abcd'[:index + 1])
            recipe = {
                'schema': 2,
                'package': {'name': package, 'version': '1', 'release': 1,
                            'summary': 'Dependency wave fixture', 'license': 'MIT'},
                'context': 'files',
                'build': {'root': {'profile': '../../profiles/bootstrap.profile.yaml'},
                          'packages': ['gcc-16-default', 'glibc-2.44-static', *([PACKAGES[index - 1]] if index else [])],
                          'pipeline': [{'runs': pipeline}],
                          'tests': [{'name': 'source-inputs', 'packages': ['diffutils'],
                                     'script': 'cmp main.c main.c'}]},
                'outputs': [{'name': package, 'lint': {'allow': ['static-archive']},
                             'files': {'license': [f'/usr/share/licenses/{package}/LICENSE']},
                             'tests': [{'name': 'installed-marker', 'script': f'test "$(/usr/bin/{package})" = "{expected}"'}]}],
            }
            (parent / 'package.yaml').write_text(yaml.safe_dump(recipe, sort_keys=False))
        command(project, 'git', 'init', '--quiet')
        command(project, 'git', 'add', '.')
        command(project, 'git', '-c', 'user.name=RPM wave test', '-c', 'user.email=wave-test@example.invalid',
                '-c', 'commit.gpgsign=false', 'commit', '--quiet', '-m', 'tests: seed fixture')
        return project

    @classmethod
    def initialise(cls, project, published, selected, release=200):
        command(project, 'git', 'add', '.')
        command(project, 'git', '-c', 'user.name=RPM wave test', '-c', 'user.email=wave-test@example.invalid',
                '-c', 'commit.gpgsign=false', 'commit', '--quiet', '--allow-empty', '-m', 'tests: freeze fixture inputs')
        command(project, 'scripts/eternal-build', 'init', '--arch', cls.arch,
                '--state', '.work/transaction/state.json', '--cache', cls.cache, '--base-url', published.as_uri(),
                '--packages', json.dumps(selected), '--build-release', release)

    def replay_app_acceptance(self, project, work):
        """Require the selective restore to reproduce the original installed-test receipt."""
        inputs = load(project, 'acceptance-inputs')
        store = inputs.objects.Local(work / 'objects')
        root = inputs.stage(store, work / 'transaction/state.json', work / 'artifacts',
                            work / 'rolling', self.arch)
        batch = work / 'restored'
        size = inputs.materialize(store, root, self.arch, ['abi-app'], batch)
        wave = abi_replay.EXPECTED['cascade']['abi-app']
        self.assertEqual({p.name for p in (batch / 'pool').iterdir()},
                         {f'source-w{wave}-abi-app', f'binary-w{wave}-abi-app-{self.arch}'})
        self.assertEqual([p.name for p in (batch / 'repository').iterdir()], [self.arch])
        command(project, 'scripts/eternal-build', 'worker', 'accept-batch',
                '--state', batch / 'transaction/state.json', '--artifacts', batch / 'pool',
                '--repository', batch / 'repository', '--packages', '["abi-app"]',
                '--arch', self.arch, '--output', batch / 'results')
        receipt = Path(f'accepted-abi-app-{self.arch}/abi-app/{self.arch}/source-manifest.json')
        restored = json.loads((batch / 'results' / receipt).read_text())
        self.assertEqual(restored['acceptance'], 'passed')
        original = json.loads((work / 'artifacts' / receipt).read_text())
        # Reports have execution-specific IDs, durations and absolute lock paths.
        acceptance = load(project, 'transaction-artifacts').acceptance
        self.assertEqual(acceptance.replay_digest(restored), acceptance.replay_digest(original))
        return size

    def verify_candidate_recovery(self, project, work):
        shadow = load(project, 'shadow')
        store = shadow.objects.Local(project / '.work/candidate-store')
        candidate = work / 'candidate'
        index = (candidate / 'candidate.json').read_bytes()
        state = json.loads((candidate / 'state.json').read_text())
        root = shadow.mirror(store, candidate, state['tree'], state['commit'])
        candidate.rename(work / 'original-candidate')
        shadow.restore(store, root, candidate, state['tree'], state['commit'])
        self.assertEqual((candidate / 'candidate.json').read_bytes(), index)

    def verify_full_reuse(self, project, previous):
        """Resume after a docs change with only source and binary artifacts."""
        work = project / '.work/full-reuse'
        pool = work / 'artifacts'
        state = work / 'transaction/state.json'
        before = json.loads((previous / 'transaction/state.json').read_text())
        (project / 'README.md').write_text('ABI fixture with unchanged recipes.\n')
        command(project, 'git', 'add', 'README.md')
        command(project, 'git', '-c', 'user.name=RPM wave test', '-c', 'user.email=wave-test@example.invalid',
                '-c', 'commit.gpgsign=false', 'commit', '--quiet', '-m', 'docs: describe ABI fixture')
        copy_builds(previous / 'artifacts', pool)
        command(project, 'scripts/eternal-build', 'resume', '--previous', previous / 'transaction/state.json',
                '--state', state, '--artifacts', pool, '--build-release', '300')
        planned = json.loads(state.read_text())
        self.assertNotEqual(planned['tree'], before['tree'])
        self.assertEqual(planned['pending'], [])
        self.assertEqual(planned['reused_from']['packages'], sorted(before['builds']))
        command(project, 'scripts/eternal-build', 'execute', '--state', state, '--artifacts', pool,
                '--output', work / 'candidate', '--cache', self.cache, '--rpmx', self.rpmx)
        self.assertEqual(json.loads(state.read_text())['builds'], before['builds'])
        self.verify_candidate_recovery(project, work)
        audit = json.loads(subprocess.check_output([
            'scripts/eternal-build', 'candidate', 'compare-tests',
            '--before', previous / 'candidate', '--before-tree', before['tree'],
            '--after', work / 'candidate', '--after-tree', planned['tree'],
        ], cwd=project))
        self.assertEqual({item['package'] for item in audit['decisions']}, set(before['builds']))
        for item in audit['decisions']:
            self.assertIn(item['action'], ('equivalent', 'not-required'), item)

    def replay_test_edit(self, project, work):
        recipe = project / 'packages/abi-app/package.yaml'
        original = recipe.read_bytes()
        state = json.loads((work / 'transaction/state.json').read_text())
        candidate = work / 'candidate'
        index = (candidate / 'candidate.json').read_bytes()
        retest = ['scripts/eternal-build', 'candidate', 'retest', '--candidate', candidate,
                  '--tree', state['tree'], '--package', 'abi-app', '--repository', work / 'rolling']
        try:
            data = yaml.safe_load(original)
            case = data['outputs'][0]['tests'][0]
            case['script'] += '\ntest -x /usr/bin/abi-app'
            recipe.write_text(yaml.safe_dump(data, sort_keys=False))
            command(project, *retest, '--output', work / 'retest')
            receipt = json.loads((work / 'retest/retest.json').read_text())
            previous = json.loads((candidate / 'packages/abi-app' / self.arch / 'source-manifest.json').read_text())
            for field in ('binaries', 'source_manifest'):
                self.assertEqual(receipt[field], previous[field])
            self.assertNotEqual(receipt['plan']['sha256'], previous['acceptance_evidence']['plan'])
            case['script'] = 'exit 1'
            recipe.write_text(yaml.safe_dump(data, sort_keys=False))
            command(project, *retest, '--output', work / 'failed-retest', success=False)
            self.assertFalse((work / 'failed-retest/retest.json').exists())
            self.assertEqual(index, (candidate / 'candidate.json').read_bytes())
        finally:
            recipe.write_bytes(original)

    def test_clean_abi_transition(self):
        project = self.project('abi', chain=False)
        wave_fixture.abi_recipes(project, FIXTURE)
        baseline = project / '.work/g0'
        planner = load(project, 'build-transaction')
        scenarios = {'g0': '1 BASELINE 0', 'cascade': '2 BASELINE 0',
                     'stable': '1 BASELINE 1', 'export': '1 ADD_EXPORT 0'}
        results = {}
        for scenario, variant in scenarios.items():
            start = time.monotonic()
            work = project / '.work' / scenario
            (project / 'packages/abi-a/files/variant').write_text(variant + '\n')
            command(project, 'git', 'add', 'packages')
            command(project, 'git', '-c', 'user.name=RPM wave test', '-c', 'user.email=wave-test@example.invalid',
                    '-c', 'commit.gpgsign=false', 'commit', '--quiet', '-m', 'tests: ' + scenario)
            state = work / 'transaction/state.json'
            published = [] if scenario == 'g0' else ['--published', (baseline / 'rolling').as_uri()]
            command(project, 'scripts/eternal-build', 'init', '--arch', self.arch, '--state', state,
                    '--cache', self.cache, '--base-url', (self.empty if not published else baseline).as_uri(),
                    '--build-release', 100 if not published else 200, *published)
            if published:
                self.assertEqual(json.loads(state.read_text())['requested'], ['abi-a'])
            command(project, 'scripts/eternal-build', 'execute', '--state', state, '--artifacts', work / 'artifacts',
                    '--output', work / 'candidate', '--cache', self.cache, '--rpmx', self.rpmx)
            (work / 'artifacts/acceptance-repository').rename(work / 'rolling')
            shutil.copy2(work / 'candidate/packages/build-state.json', work / 'rolling')
            result = wave_fixture.abi_result(work, self.arch, planner)
            if published:
                command(project, *wave_fixture.client_command(FIXTURE, self.arch, self.tools, work,
                                                              1 if scenario == 'export' else 2))
                result['clean_install'] = 'passed'
            result['elapsed_s'] = round(time.monotonic() - start, 3)
            if scenario == 'cascade':
                result['restored_bytes'] = self.replay_app_acceptance(project, work)
                self.replay_test_edit(project, work)
            results[scenario] = result
            print(scenario, result, flush=True)

        abi_replay.verify_results(self.arch, results)
        exported = project / '.work/export'
        self.verify_candidate_recovery(project, exported)
        self.verify_full_reuse(project, exported)
        report = {'event': 'complete', 'base': os.getenv('GITHUB_SHA', 'local'), 'arch': self.arch,
                  'attempt': int(os.getenv('GITHUB_RUN_ATTEMPT', '1')), 'results': results,
                  'expected': abi_replay.EXPECTED}
        (project / 'abi-report.json').write_text(json.dumps(report, indent=2) + '\n')

    def test_generic_consumer_follows_new_stream_while_pinned_consumer_stays(self):
        project = self.project('provider-switch')
        # Both consumers build against A before D is visible. D provides the
        # newer virtual capability while A remains in the repository.
        for name in PACKAGES:
            path = project / 'packages' / name / 'package.yaml'
            recipe = yaml.safe_load(path.read_text())
            if name in ('wave-a', 'wave-d'):
                recipe['package']['version'] = '3' if name == 'wave-a' else '4'
                recipe['outputs'][0]['dependencies'] = {'provides': ['wave-api = ${package.version}']}
            if name != 'wave-a':
                recipe['build']['packages'][-1] = {'wave-b': 'wave-api', 'wave-c': 'wave-a', 'wave-d': 'wave-b'}[name]
                (path.parent / 'files/marker.h').write_text('#define INPUT_MARKER "stable"\n')
            path.write_text(yaml.safe_dump(recipe, sort_keys=False))
        self.initialise(project, self.empty, PACKAGES)
        state = project / '.work/transaction/state.json'
        artifacts = project / '.work/artifacts'
        executor = load(project, 'build-waves').LocalExecutor(artifacts, self.cache, self.rpmx)
        planner = load(project, 'build-transaction')
        for expected in (['wave-a'], ['wave-b', 'wave-c'], ['wave-d'], ['wave-b']):
            current = json.loads(state.read_text())
            self.assertEqual(current['pending'], expected)
            if expected == ['wave-b']:
                self.assertEqual(current['builds']['wave-b']['targets'][self.arch]['locked'], {'wave-a': ['wave-a']})
                self.assertEqual(current['reasons']['wave-b'], [
                    f'wave-api provider changed from wave-a to wave-d on {self.arch}'])
            executor.build_wave(state)
            self.advance(planner, state, artifacts)
        final = json.loads(state.read_text())
        self.assertEqual(final['pending'], [])
        self.assertEqual(final['reasons'], {})
        locks = planner.published_locks(final)
        self.assertEqual(locks['wave-b'][self.arch], {'wave-d': ['wave-d']})
        self.assertEqual(locks['wave-c'][self.arch], {'wave-a': ['wave-a']})

    def test_new_stream_in_a_cycle_waits_for_a_compatible_candidate(self):
        project = self.project('new-stream-cycle')
        path = project / 'packages/wave-a/package.yaml'
        recipe = yaml.safe_load(path.read_text())
        recipe['build']['packages'].append('wave-b >= 2')
        path.write_text(yaml.safe_dump(recipe, sort_keys=False))
        path = project / 'packages/wave-b/package.yaml'
        recipe = yaml.safe_load(path.read_text())
        recipe['package']['version'] = '2'
        path.write_text(yaml.safe_dump(recipe, sort_keys=False))
        self.initialise(project, self.published, ['wave-a', 'wave-b'])
        state = project / '.work/transaction/state.json'
        planned = json.loads(state.read_text())
        self.assertEqual(planned['pending'], ['wave-b'])
        self.assertIn('wave-a', planned['blocked'])
        artifacts = project / '.work/artifacts'
        load(project, 'build-waves').LocalExecutor(artifacts, self.cache, self.rpmx).build_wave(state)
        self.advance(load(project, 'build-transaction'), state, artifacts)
        planned = json.loads(state.read_text())
        self.assertIn('wave-a', planned['pending'])
        self.assertNotIn('wave-a', planned['blocked'])
        record = json.loads((state.parent / f'readiness/wave-1/wave-a/{self.arch}/inputs/{self.arch}.json').read_text())
        selected = [package for packages in record['inputs']['root']['packages'].values()
                    for package in packages if package['name'] == 'wave-b']
        self.assertEqual(len(selected), 1)
        self.assertTrue(selected[0]['evr'].startswith('2-'))

    def test_new_cycle_without_a_seed_reports_missing_inputs_before_dispatch(self):
        project = self.project('unseeded-cycle')
        path = project / 'packages/wave-a/package.yaml'
        recipe = yaml.safe_load(path.read_text())
        recipe['build']['packages'].append('wave-b')
        path.write_text(yaml.safe_dump(recipe, sort_keys=False))
        result = command(project, 'scripts/eternal-build', 'init',
                         '--arch', self.arch, '--state', '.work/transaction/state.json',
                         '--base-url', self.empty.as_uri(), '--packages', json.dumps(['wave-a', 'wave-b']),
                         '--build-release', 200, success=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((project / '.work/transaction/state.json').exists())
        self.assertIn('compatible seed', (project / 'commands.log').read_text())
        self.assertFalse((project / '.work/artifacts').exists())

    def scenario(self, name, *, change=True):
        project = self.project(name)
        if change:
            (project / 'packages/wave-a/files/marker.h').write_text('#define INPUT_MARKER "new"\n')
        self.initialise(project, self.published, ['wave-a'])
        return project

    def build(self, project, *, maximum=8, success=True):
        return command(project, 'scripts/eternal-build', 'execute', '--state', '.work/transaction/state.json',
                       '--artifacts', '.work/artifacts', '--output', '.work/candidate', '--cache', self.cache,
                       '--rpmx', self.rpmx, '--max-waves', maximum, success=success)

    def test_queue_revalidates_original_locks_and_accepts_without_rebuilding(self):
        project = self.project('queue')
        recipe = project / 'packages/wave-d/package.yaml'
        recipe.write_text(recipe.read_text().replace('new/a', 'old/a'))
        self.initialise(project, self.published, ['wave-d'])
        self.build(project)
        old = json.loads((project / '.work/transaction/state.json').read_text())
        # A newer manifest triggers fresh resolution. Keep the locked RPM bytes.
        base = project / '.work/base'
        shutil.copytree(self.published, base)
        planner = load(project, 'build-transaction')
        (base / 'rolling/build-state.json').write_text(json.dumps({
            'hashes': {}, 'commit': old['commit'], 'consumed': planner.published_inputs(self.baseline),
        }))
        # The libpng queue transition changed selection and publication code.
        for module in ('planner/inputs.py', 'evidence/generation.py'):
            with (project / 'scripts/eternal_build' / module).open('a') as stream:
                stream.write('\n# independent change\n')
        command(project, 'git', 'add', 'scripts/eternal_build')
        command(project, 'git', '-c', 'user.name=RPM wave test', '-c', 'user.email=wave-test@example.invalid',
                '-c', 'commit.gpgsign=false', 'commit', '--quiet', '-m', 'build: change selection and publication')
        pool = project / '.work/queued-pool'
        for path in (project / '.work/artifacts').iterdir():
            if path.name.startswith(('source-w', 'binary-w')):
                shutil.copytree(path, pool / path.name)
        state = project / '.work/queued/state.json'
        init = ['scripts/eternal-build', 'init', '--queue-base', old['commit'],
                '--published', (base / 'rolling').as_uri(), '--base-url', base.as_uri(),
                '--arch', self.arch, '--state', state, '--cache', self.cache, '--build-release', 300,
                '--packages', '["wave-d"]', '--artifacts', pool]
        self.assertNotEqual(command(project, *init, success=False).returncode, 0)
        self.assertIn('no complete checkpoint', (project / 'commands.log').read_text())
        self.assertFalse(state.exists())
        command(project, *init, '--checkpoint', '.work/transaction/state.json')
        queued = json.loads(state.read_text())
        self.assertEqual(queued['pending'], [])
        self.assertEqual(queued['builds'], old['builds'])
        self.assertNotEqual(queued['tree'], old['tree'])
        self.assertNotIn('repositories', queued)
        candidate = project / '.work/queued-candidate'
        command(project, 'scripts/eternal-build', 'execute', '--state', state, '--artifacts', pool,
                '--output', candidate, '--cache', self.cache, '--rpmx', self.rpmx)
        load(project, 'transaction-artifacts').verify_candidate(candidate, queued['tree'], queued['commit'])

    def test_unchanged_chain_rebuilds_against_one_published_snapshot(self):
        project = self.project('parallel')
        for name in PACKAGES:
            path = project / 'packages' / name / 'package.yaml'
            path.write_text(path.read_text().replace('new/a', 'old/a'))
        self.initialise(project, self.published, PACKAGES)
        state = project / '.work/transaction/state.json'
        self.assertEqual(json.loads(state.read_text())['pending'], PACKAGES)
        waves = load(project, 'build-waves')
        replay = batch_fixture.NativeReplay(project, load(project, 'native-batch'), command,
                                            self.arch, self.cache, self.rpmx)

        local = waves.LocalExecutor(replay.pool, self.cache, self.rpmx)
        executor = batch_fixture.RecoveryExecutor(replay, local)
        waves.build(waves.Execute(state=state, artifacts=replay.pool, cache=self.cache, rpmx=self.rpmx,
                                  output=project / '.work/candidate', max_waves=1), executor)
        result = json.loads(state.read_text())
        self.assertEqual(result['interfaces'], result['baseline_interfaces'])
        self.assertEqual(result['wave'], 1)
        self.assertEqual(result['pending'], [])

    def test_same_wave_generator_change_rebuilds_consumer_before_acceptance(self):
        project = self.project('generator')
        # Change only C's installed executable, keeping its header and archive.
        for name, expected in [('wave-c', 'generated'), ('wave-d', 'generated/d')]:
            path = project / 'packages' / name / 'package.yaml'
            recipe = yaml.safe_load(path.read_text())
            step = recipe['build']['pipeline'][0]
            if name == 'wave-c':
                step['runs'] += """printf '%s\\n' '#include <stdio.h>' 'int main(void) { puts("generated"); }' > gen.c
gcc -static gen.c -o "$STAGE/usr/bin/wave-c"
"""
            else:
                step['runs'] = """printf '#define INPUT_MARKER "%s"\\n' "$(wave-c)" > marker.h
""" + step['runs']
            recipe['outputs'][0]['tests'][0]['script'] = f'test "$(/usr/bin/{name})" = "{expected}"'
            path.write_text(yaml.safe_dump(recipe, sort_keys=False))
        # This generator change specifically requires regenerating D's marker.
        (project / 'rebuild-policy.yaml').write_text('wave-c: [wave-d]\n')
        self.initialise(project, self.published, ['wave-c', 'wave-d'])
        state = project / '.work/transaction/state.json'
        self.assertEqual(json.loads(state.read_text())['pending'], ['wave-c', 'wave-d'])
        self.build(project)
        result = json.loads(state.read_text())
        self.assertEqual({k: v['wave'] for k, v in result['builds'].items()}, {'wave-c': 0, 'wave-d': 1})
        old, = self.baseline['builds']['wave-c']['targets'][self.arch]['rpms']
        new, = result['builds']['wave-c']['targets'][self.arch]['rpms']
        self.assertEqual([item[0] for item in new['payload'] if item not in old['payload']], ['/usr/bin/wave-c'])
        published = json.loads((project / '.work/candidate/packages/build-state.json').read_text())
        self.assertIn('wave-c', published['consumed']['wave-d'][self.arch])
        self.assertIn('wave-c', published['locked']['wave-d'][self.arch]['wave-c'])

    def test_four_waves_use_exact_previous_rpms_and_accept_the_final_repository(self):
        project = self.scenario('four-waves')
        self.build(project)
        state = json.loads((project / '.work/transaction/state.json').read_text())
        self.assertEqual(state['wave'], 4)
        self.assertEqual(state['pending'], [])
        self.assertEqual({name: data['wave'] for name, data in state['builds'].items()}, dict(zip(PACKAGES, range(4))))
        for index, package in enumerate(PACKAGES):
            with self.subTest(package=package):
                bundle = project / f'.work/artifacts/source-w{index}-{package}'
                lock = json.loads((bundle / f'inputs/{self.arch}.json').read_text())['inputs']['root']
                locked = [entry for entries in lock['packages'].values() for entry in entries]
                if index:
                    provider = PACKAGES[index - 1]
                    dependency, = [entry for entry in locked if entry['name'] == provider]
                    rpm, = state['builds'][provider]['targets'][self.arch]['rpms']
                    algorithm, expected = dependency['checksum'].split(':', 1)
                    self.assertEqual(expected, rpm[algorithm])
                    self.assertNotEqual(rpm['sha256'], self.baseline['builds'][provider]['targets'][self.arch]['rpms'][0]['sha256'])
                accepted = project / f'.work/artifacts/accepted-{package}-{self.arch}/{package}/{self.arch}'
                record = json.loads((accepted / 'source-manifest.json').read_text())
                self.assertEqual(record['acceptance'], 'passed')
                self.assertEqual(record['acceptance_repository'], state['repositories'][self.arch])
                report = json.loads((accepted / 'acceptance/results.json').read_text())
                self.assertEqual(report['outcome'], 'passed')
                self.assertEqual(len(report['tests']), 1)
        # D's installed test asserts the literal new/a/b/c/d, independently of
        # the planner's interface records. Every candidate byte is inventoried.
        candidate = project / '.work/candidate'
        manifest = json.loads((candidate / 'candidate.json').read_text())
        for name, expected in manifest['files'].items():
            self.assertEqual(hashlib.sha256((candidate / name).read_bytes()).hexdigest(), expected)
        exported = load(project, 'transaction-artifacts')
        exported.verify_candidate(candidate, state['tree'], state['commit'])

        # A new commit changes only D. Keep A/B/C's exact source records and
        # binaries, rebuild D, then accept all four against the new repository.
        before = state
        source = project / 'packages/wave-d/files/main.c'
        source.write_text(source.read_text().replace('puts(INPUT_MARKER SUFFIX)', 'puts(INPUT_MARKER SUFFIX "!")'))
        recipe = project / 'packages/wave-d/package.yaml'
        recipe.write_text(recipe.read_text().replace('new/a/b/c/d', 'new/a/b/c/d!'))
        command(project, 'git', 'add', '.')
        command(project, 'git', '-c', 'user.name=RPM wave test', '-c', 'user.email=wave-test@example.invalid',
                '-c', 'commit.gpgsign=false', 'commit', '--quiet', '-m', 'wave-d: change installed marker')
        reused = project / '.work/reused-artifacts'
        copy_builds(project / '.work/artifacts', reused)
        state_path = project / '.work/reused/state.json'
        command(project, 'scripts/eternal-build', 'resume', '--previous',
                '.work/transaction/state.json', '--state', state_path, '--artifacts', reused, '--build-release', '300')
        planned = json.loads(state_path.read_text())
        self.assertEqual(planned['pending'], ['wave-d'])
        self.assertEqual(planned['reused_from']['packages'], PACKAGES[:3])
        command(project, 'scripts/eternal-build', 'execute', '--state', state_path, '--artifacts', reused,
                '--output', '.work/reused-candidate', '--cache', self.cache, '--rpmx', self.rpmx)
        after = json.loads(state_path.read_text())
        self.assertNotEqual(after['commit'], before['commit'])
        self.assertEqual(after['builds']['wave-d']['wave'], 4)
        for package in PACKAGES[:3]:
            self.assertEqual(after['builds'][package], before['builds'][package])
        for package in PACKAGES:
            report = json.loads((reused / f'accepted-{package}-{self.arch}/{package}/{self.arch}/acceptance/results.json').read_text())
            self.assertEqual(report['outcome'], 'passed')

    def test_fresh_binary_worker_needs_only_the_bundle_and_locked_payloads(self):
        project = self.scenario('offline-worker')
        waves = load(project, 'build-waves')
        planner = load(project, 'build-transaction')
        state = project / '.work/transaction/state.json'
        artifacts = project / '.work/artifacts'
        waves.LocalExecutor(artifacts, self.cache, self.rpmx).build_wave(state)
        self.advance(planner, state, artifacts)
        replay = batch_fixture.NativeReplay(project, load(project, 'native-batch'), command,
                                            self.arch, self.cache, self.rpmx)
        replay.prepare(['wave-b'])
        manifest = json.loads((replay.inputs / 'wave-b/bundle/manifest.json').read_text())
        shutil.rmtree(manifest['repository_path'])
        state.rename(project / '.work/saved-state.json')
        artifacts.rename(project / '.work/saved-artifacts')
        # The worker has only its pinned source bundle, checkpoint and locked payloads.
        output = replay.run(['wave-b']) / 'wave-b' / self.arch
        replay.report()
        rpm, = output.glob('*.rpm')
        self.assertTrue(rpm.is_file())
        record = json.loads((output / 'source-manifest.json').read_text())
        self.assertIn('wave-a', record['consumed'])

    def test_release_only_rebuild_stops_without_consumers(self):
        project = self.scenario('unchanged', change=False)
        waves = load(project, 'build-waves')
        planner = load(project, 'build-transaction')
        state = project / '.work/transaction/state.json'
        artifacts = project / '.work/artifacts'
        waves.LocalExecutor(artifacts, self.cache, self.rpmx).build_wave(state)
        self.advance(planner, state, artifacts)
        result = json.loads(state.read_text())
        self.assertEqual(result['pending'], [])
        self.assertEqual(set(result['builds']), {'wave-a'})
        self.assertNotEqual(result['builds']['wave-a']['targets'][self.arch]['rpms'][0]['sha256'],
                            self.baseline['builds']['wave-a']['targets'][self.arch]['rpms'][0]['sha256'])
        self.assertEqual(result['interfaces']['wave-a'], result['baseline_interfaces']['wave-a'])

    def test_failed_wave_prevents_dependents_acceptance_and_export(self):
        project = self.project('failed-build')
        (project / 'packages/wave-a/files/marker.h').write_text('#define INPUT_MARKER "new"\n')
        recipe = project / 'packages/wave-b/package.yaml'
        data = yaml.safe_load(recipe.read_text())
        data['build']['pipeline'][0]['runs'] = 'exit 42\n'
        recipe.write_text(yaml.safe_dump(data, sort_keys=False))
        self.initialise(project, self.published, ['wave-a'])
        self.assertNotEqual(self.build(project, success=False).returncode, 0)
        state = json.loads((project / '.work/transaction/state.json').read_text())
        self.assertEqual(state['pending'], ['wave-b'])
        self.assertEqual(set(state['builds']), {'wave-a'})
        report = json.loads((project / f'.work/artifacts/binary-w1-wave-b-{self.arch}/wave-b/{self.arch}/run-report.json').read_text())
        self.assertEqual(report['primary']['code'], 'RPMX-SANDBOX-002')
        self.assertIn('42', report['primary']['message'])
        self.assertFalse(list((project / '.work/artifacts').glob('source-w*-wave-c')))
        self.assertFalse((project / '.work/artifacts/acceptance-repository').exists())
        self.assertFalse((project / '.work/candidate').exists())

    def test_failed_acceptance_prevents_export(self):
        project = self.project('failed-acceptance')
        # The old baseline builds successfully. Its installed tests require
        # the new marker, so these exact old RPMs must fail acceptance.
        shutil.copytree(self.baseline_project / '.work', project / '.work',
                        ignore=shutil.ignore_patterns('prepared-w*'))
        self.assertNotEqual(self.build(project, success=False).returncode, 0)
        self.assertTrue((project / '.work/artifacts/acceptance-repository').is_dir())
        accepted = project / f'.work/artifacts/accepted-wave-a-{self.arch}/wave-a/{self.arch}'
        report = json.loads((accepted / 'acceptance/results.json').read_text())
        self.assertNotEqual(report['outcome'], 'passed')
        test, = report['tests']
        self.assertEqual(test['name'], 'installed-marker')
        self.assertEqual(test['status'], 'failed')
        self.assertEqual(test['primary']['code'], 'RPMX-TEST-003')
        self.assertFalse((project / '.work/candidate').exists())

    def test_unsettled_cycle_fails_at_the_wave_limit(self):
        project = self.project('cycle')
        recipe = project / 'packages/wave-a/package.yaml'
        data = yaml.safe_load(recipe.read_text())
        data['build']['packages'].append('wave-b')
        recipe.write_text(yaml.safe_dump(data, sort_keys=False))
        (recipe.parent / 'files/marker.h').write_text('#include <wave-b.h>\n#define INPUT_MARKER WAVE_B\n')
        self.initialise(project, self.published, ['wave-a'])
        self.assertNotEqual(self.build(project, maximum=2, success=False).returncode, 0)
        self.assertIn('rebuild closure did not settle', (project / 'commands.log').read_text())
        self.assertFalse((project / '.work/artifacts/acceptance-repository').exists())
        self.assertFalse((project / '.work/candidate').exists())


if __name__ == '__main__':
    unittest.main()
