"""Test the shell publisher with real RPM tools and a local S3 CLI substitute.

Requires rpmx, rpmbuild, createrepo_c, mergerepo_c, modifyrepo_c, gpg and jq.
If dnf5 is available and the test runs as root, also test client transactions.
"""

import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

from test_candidate_release import ARCHES, SHA, candidate_fixture


ROOT = Path(__file__).resolve().parents[1]
TOOLS = ('rpmx', 'rpmbuild', 'createrepo_c', 'mergerepo_c', 'modifyrepo_c', 'gpg', 'jq')
FAKE_AWS = '''#!/usr/bin/env python3
import fnmatch, json, os, pathlib, shutil, sys
args = sys.argv[1:]
if args[:1] == ['--endpoint-url']:
    args = args[2:]
with open(os.environ['AWS_TEST_LOG'], 'a') as log:
    log.write(json.dumps(args) + '\\n')
if os.environ.get('AWS_TEST_FAIL'):
    sys.exit('AccessDenied')
root = pathlib.Path(os.environ['AWS_TEST_ROOT'])
def option(name):
    return args[args.index(name) + 1]
def local(uri):
    return root / uri.removeprefix('s3://')
if args[:2] == ['s3api', 'list-objects-v2']:
    bucket = root / option('--bucket')
    keys = sorted(f.relative_to(bucket).as_posix() for f in bucket.rglob('*')
                  if f.is_file() and f.relative_to(bucket).as_posix().startswith(option('--prefix')))
    print(json.dumps({'Contents': [{'Key': k} for k in keys[:int(option('--max-keys')) if '--max-keys' in args else None]]}))
elif args[:2] == ['s3', 'cp']:
    source, dest = args[2:4]
    if source.startswith('s3://') and source.endswith('.rpm'):
        sys.exit('Historical RPM download forbidden')
    source = local(source) if source.startswith('s3://') else pathlib.Path(source)
    dest = local(dest) if dest.startswith('s3://') else pathlib.Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, dest)
elif args[:2] == ['s3', 'sync']:
    source, dest = args[2:4]
    if source.startswith('s3://'):
        sys.exit('Historical repository sync forbidden')
    source, dest = pathlib.Path(source), local(dest)
    excludes = [args[i + 1] for i, arg in enumerate(args) if arg == '--exclude']
    for f in source.rglob('*'):
        rel = f.relative_to(source).as_posix()
        if f.is_file() and not any(fnmatch.fnmatchcase(rel, pattern) for pattern in excludes):
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, target)
else:
    sys.exit('Unexpected AWS command: ' + repr(args))
'''


def command(*args, **kwargs):
    result = subprocess.run([str(arg) for arg in args], capture_output=True, text=True, **kwargs)
    if result.returncode:
        raise AssertionError(f'{args}\n{result.stdout}\n{result.stderr}')
    return result.stdout


def build_fixtures(root):
    root.mkdir(exist_ok=True)
    for name, version, payload, requirement in (
        ('publish-fixture', '1', 'fixture', ''),
        ('publish-fixture', '2', 'fixture', 'Requires: /opt/publish-test/kept'),
        ('publish-kept', '1', 'kept', ''),
    ):
        spec = root / f'{name}-{version}.spec'
        spec.write_text(f'''Name: {name}
Version: {version}
Release: 1
Summary: Repository publication fixture
License: MIT
BuildArch: noarch
{requirement}
%description
Disposable publication test.
%install
mkdir -p %{{buildroot}}/opt/publish-test
printf '%s\\n' '{version}' > %{{buildroot}}/opt/publish-test/{payload}
%files
/opt/publish-test/{payload}
''')
        command('rpmbuild', '-ba', '--define', f'_topdir {root}', spec)


@unittest.skipUnless(all(shutil.which(tool) for tool in TOOLS), 'RPM publishing tools required')
class PublishTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.fixtures.cleanup)
        cls.fixture_root = Path(cls.fixtures.name)
        build_fixtures(cls.fixture_root)
        cls.key = cls.fixture_root / 'signing.asc'
        command('rpmx', 'keygen', '--bits', '2048', '--output', cls.key)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.packages = self.work / 'out'
        self.site = self.work / 'site'
        self.bucket = self.work / 'storage/packages'
        self.bucket.mkdir(parents=True)
        self.log = self.work / 'aws.log'
        self.bin = self.work / 'bin'
        self.bin.mkdir()
        aws = self.bin / 'aws'
        aws.write_text(FAKE_AWS)
        aws.chmod(0o755)
        self.env = dict(os.environ, PATH=f'{self.bin}:{os.environ["PATH"]}',
                        AWS_TEST_ROOT=str(self.bucket.parent), AWS_TEST_LOG=str(self.log))

    def inputs(self, version, kept=False):
        shutil.rmtree(self.packages, ignore_errors=True)
        binary = self.packages / 'x86_64'
        source = binary / 'src'
        source.mkdir(parents=True)
        names = [f'publish-fixture-{version}-1']
        if kept:
            names.append('publish-kept-1-1')
        for name in names:
            shutil.copy(self.fixture_root / f'RPMS/noarch/{name}.noarch.rpm', binary)
            shutil.copy(self.fixture_root / f'SRPMS/{name}.src.rpm', source)

    def publish(self, signed=False, success=True):
        args = [ROOT / 'scripts/publish-bucket.sh', '--packages', self.packages,
                '--output', self.site, '--bucket', 'packages', '--base-url', 'https://example.invalid']
        if signed:
            args += ['--signing-key', self.key, '--public-key', str(self.key) + '.pub']
        result = subprocess.run([str(arg) for arg in args], env=self.env, capture_output=True, text=True)
        if success:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
        return result

    def records(self, channel, arch='x86_64'):
        repo = self.bucket / channel / arch
        idx = ET.parse(repo / 'repodata/repomd.xml')
        href = idx.find("{*}data[@type='primary']/{*}location").get('href')
        data = ET.fromstring(gzip.decompress((repo / href).read_bytes()))
        records = {(p.findtext('{*}name'), p.find('{*}version').get('ver')) for p in data}
        self.assertEqual(len(data), len(records), 'duplicate package records')
        return records

    def operations(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_promote_partial_candidate_preserves_unchanged_binaries_and_sources(self):
        self.inputs('1', kept=True)
        self.publish()
        shutil.copytree(self.bucket / 'rolling/x86_64', self.bucket / 'rolling/aarch64')
        from eternal_build.adapters import repository as planner
        baseline = {}
        for arch in ARCHES:
            frozen = self.work / 'baseline' / arch
            command('mergerepo_c', '--repo', (self.bucket / 'rolling' / arch).as_uri(),
                    '--outputdir', frozen, '--no-database', '--nogroups', '--noupdateinfo', '--compress-type=gz')
            baseline[arch] = planner.baseline_packages(frozen)
        tree = command('git', '-C', ROOT, 'rev-parse', 'HEAD^{tree}').strip()
        binary = self.fixture_root / 'RPMS/noarch/publish-fixture-2-1.noarch.rpm'
        source = self.fixture_root / 'SRPMS/publish-fixture-2-1.src.rpm'
        candidate = candidate_fixture(self.work / 'transaction', binary, source, baseline, tree)
        kept_bytes = (self.bucket / 'rolling/x86_64/publish-kept-1-1.noarch.rpm').read_bytes()
        release = self.work / 'release'
        args = ['python3', ROOT / 'scripts/transaction-artifacts.py', 'release', '--candidate', candidate,
                '--output', release, '--source-sha', SHA, '--base-url', self.bucket.as_uri(), '--signing-key', self.key]
        command(*args)
        kept, = (release / '_baseline/x86_64').glob('*.rpm')
        self.assertEqual(kept.read_bytes(), kept_bytes, 'published RPMs must remain byte-for-byte immutable')
        signed = release / 'probe/x86_64' / binary.name
        self.assertEqual(subprocess.check_output(['rpm2cpio', str(binary)]),
                         subprocess.check_output(['rpm2cpio', str(signed)]))
        self.packages = release
        self.publish(signed=True)
        for arch in ARCHES:
            self.assertEqual(self.records('rolling', arch), {('publish-fixture', '2'), ('publish-kept', '1')})
        self.assertEqual(self.records('rolling', 'SRPMS'), {('publish-fixture', '2'), ('publish-kept', '1')})
        state = json.loads((self.bucket / 'rolling/build-state.json').read_text())
        self.assertEqual(state['candidate_commit'], SHA)
        self.assertEqual(state['tree'], tree)
        from eternal_build.evidence.generation import authenticate, read_index, restore
        base = (self.bucket / 'rolling').as_uri()
        authenticate(base, state)
        with self.assertRaises(subprocess.CalledProcessError):
            authenticate(base, dict(state, tree='tampered'))
        for arch in ARCHES:
            directory = self.work / 'published' / arch
            command('mergerepo_c', '--repo', base + '/' + arch, '--outputdir', directory,
                    '--no-database', '--nogroups', '--noupdateinfo', '--compress-type=gz')
            inventory = planner.baseline_packages(directory)
            ref = state['evidence'][arch]
            records = read_index(base, arch, ref, inventory)
            self.assertEqual(len(records), 2)
            catalog = {'probe': {'targets': {arch: {'sources': [rpm['source'] for rpm in records]}}}}
            transaction = {'published': state, 'arches': [arch], 'baseline': {arch: inventory},
                           'catalog': catalog, 'policy': {}, 'baseline_interfaces': {}}
            inventory[0]['requires'] = ['forged']
            restore(transaction, base)
            self.assertNotIn('forged', inventory[0]['requires'])
            key = transaction['baseline_interfaces']['probe'][arch]
            self.assertEqual(set(transaction['surfaces'][key]), {'publish-fixture', 'publish-kept'})
            with self.assertRaisesRegex(ValueError, 'RPM mismatch'):
                read_index(base, arch, ref, [dict(item, checksum='sha256:bad') for item in inventory])
            path = self.bucket / 'rolling/evidence' / ref
            data = path.read_bytes()
            path.write_bytes(data + b'x')
            with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
                read_index(base, arch, ref, inventory)
            path.write_bytes(data)
        # Reusing the same candidate keeps existing signatures and exact RPM bytes.
        retry = self.work / 'retry-release'
        args[args.index('--output') + 1] = retry
        command(*args)
        self.assertEqual((retry / 'probe/x86_64' / binary.name).read_bytes(), signed.read_bytes())
        # A change outside the candidate's replaced families makes it stale.
        rolling = self.bucket / 'rolling/x86_64'
        metadata = planner.primary(rolling)
        for package in metadata:
            if package.findtext('{*}name') == 'publish-kept':
                package.find('{*}checksum').text = '0' * 64
        changed = self.work / 'changed-primary.xml'
        ET.ElementTree(metadata).write(changed, encoding='utf-8', xml_declaration=True)
        command('modifyrepo_c', '--mdtype', 'primary', '--compress', '--compress-type=gz',
                '--unique-md-filenames', changed, rolling / 'repodata')
        args[args.index('--output') + 1] = self.work / 'stale-release'
        result = subprocess.run(list(map(str, args)), capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('published baseline moved', result.stderr)
        self.assertFalse((self.work / 'stale-release').exists())

    def test_signed_delta_reuses_only_authenticated_unchanged_evidence(self):
        self.check_delta(True)

    def test_unsigned_delta_does_not_fetch_unchanged_binaries_or_sources(self):
        self.check_delta(False)

    def check_delta(self, signed):
        from eternal_build.adapters import repository
        from eternal_build.evidence import generation
        from eternal_build.services.rolling import inventory
        self.inputs('1', kept=True)
        shutil.copytree(self.packages / 'x86_64', self.packages / 'aarch64')
        (self.packages / 'probe').mkdir()
        for arch in ARCHES:
            (self.packages / arch).rename(self.packages / 'probe' / arch)
        prior = {'commit': SHA}
        if signed:
            generation.publish(self.packages, list(ARCHES), prior, self.key)
        (self.packages / 'build-state.json').write_text(json.dumps(prior))
        self.publish(signed=signed)
        rolling = self.bucket / 'rolling'
        baseline = {arch: repository.baseline_packages(rolling / arch) for arch in ARCHES}
        for arch, records in baseline.items():
            for record in records:
                record['url'] = (rolling / arch / record['url']).as_uri()
        tree = command('git', '-C', ROOT, 'rev-parse', 'HEAD^{tree}').strip()
        binary = self.fixture_root / 'RPMS/noarch/publish-fixture-2-1.noarch.rpm'
        source = self.fixture_root / 'SRPMS/publish-fixture-2-1.src.rpm'
        candidate = candidate_fixture(self.work / 'transaction', binary, source, baseline, tree)
        delta = self.work / 'delta'
        prepare = [ROOT / 'scripts/eternal-build', 'publish', '--candidate', candidate,
                   '--source-sha', SHA, '--base-url', self.bucket.as_uri()]
        args = [*prepare, '--incremental', '--output', delta]
        if signed:
            args.extend(['--signing-key', self.key])
            manifest = rolling / 'build-state.json'
            manifest.write_text(json.dumps(dict(prior, commit='forged')))
            with self.assertRaisesRegex(AssertionError, 'BAD signature'):
                command(*args)
            manifest.write_text(json.dumps(prior))
        # Even the origin cannot serve a retained RPM during preparation.
        held = list(rolling.glob('*/publish-kept*.rpm'))
        self.assertEqual(len(held), 3)
        for path in held:
            path.rename(path.with_suffix('.held'))
        command(*args)
        for path in held:
            path.with_suffix('.held').rename(path)
        self.assertEqual(len(list(delta.rglob('*.rpm'))), 3)
        self.assertFalse((delta / '_baseline').exists())
        if not signed:
            # Full staging can rename retained files to their digest. Compare
            # every logical identity and byte checksum independently of href.
            full = self.work / 'full'
            command(*prepare, '--output', full)
            command(ROOT / 'scripts/publish-repo.sh', '--packages', full, '--output', self.work / 'mirror')
        self.packages = delta
        if signed:
            manifest = json.loads((delta / 'build-state.json').read_bytes())
            evidence = delta / 'evidence' / manifest['evidence']['x86_64']
            intact = evidence.read_bytes()
            evidence.write_bytes(b'damaged')
            self.log.write_text('')
            self.assertIn('evidence checksum mismatch', self.publish(signed=True, success=False).stderr)
            self.assertFalse(any(op[:2] == ['s3', 'sync'] for op in self.operations()))
            evidence.write_bytes(intact)
            signature = delta / '.rolling/SRPMS/repodata/repomd.xml.asc'
            intact = signature.read_bytes()
            signature.write_bytes(b'damaged')
            self.publish(signed=True, success=False)
            signature.write_bytes(intact)
        self.publish(signed=signed)
        state = json.loads((rolling / 'build-state.json').read_bytes())
        generation.authenticate(rolling.as_uri(), state)
        for arch in (*ARCHES, 'SRPMS'):
            self.assertEqual(self.records('rolling', arch), {('publish-fixture', '2'), ('publish-kept', '1')})
            if not signed:
                expected = inventory(self.work / 'mirror/rolling' / arch)
                self.assertEqual({k: v[:2] for k, v in inventory(rolling / arch).items()},
                                 {k: v[:2] for k, v in expected.items()})
            for algorithm, checksum, name in inventory(rolling / arch).values():
                self.assertEqual(repository.digest(rolling / arch / name, algorithm), checksum)
            if signed and arch != 'SRPMS':
                records = generation.read_index(rolling.as_uri(), arch, state['evidence'][arch],
                                                repository.baseline_packages(rolling / arch))
                self.assertEqual(len(records), 2)
        # A retry of the accepted candidate must preserve the published bytes.
        retry = self.work / 'retry'
        args[args.index('--output') + 1] = retry
        if not signed:
            for path in rolling.glob('*/*.rpm'):
                path.unlink()
        command(*args)
        for rpm in delta.rglob('*.rpm'):
            self.assertEqual(rpm.read_bytes(), (retry / rpm.relative_to(delta)).read_bytes())

    def test_incremental_rolling_keeps_bucket_objects_and_rejects_stale_indexes(self):
        from eternal_build.adapters import repodata
        self.inputs('1', kept=True)
        shutil.copytree(self.packages / 'x86_64', self.packages / 'aarch64')
        self.publish()
        self.inputs('2')
        shutil.copytree(self.packages / 'x86_64', self.packages / 'aarch64')
        for arch in (*ARCHES, 'SRPMS'):
            repo = self.bucket / 'rolling' / arch
            repodata.snapshot(repo.as_uri(), self.packages / '.rolling' / arch, None)
        index = self.bucket / 'rolling/SRPMS/repodata/repomd.xml'
        original = index.read_bytes()
        index.write_bytes(original + b' ')
        self.log.write_text('')
        self.assertIn('moved during publication', self.publish(success=False).stderr)
        self.assertFalse(any(op[:2] == ['s3', 'sync'] or op[:2] == ['s3', 'cp']
                             and not op[2].startswith('s3://') for op in self.operations()))
        index.write_bytes(original)
        for channel in ('rolling', 'archive'):
            kept, = (self.bucket / channel / 'x86_64').glob('publish-kept*.rpm')
            kept.rename(kept.with_suffix('.held'))
            self.assertIn('missing retained object', self.publish(success=False).stderr)
            kept.with_suffix('.held').rename(kept)
        self.publish()
        for arch in (*ARCHES, 'SRPMS'):
            self.assertEqual(self.records('rolling', arch), {('publish-fixture', '2'), ('publish-kept', '1')})
            self.assertEqual(self.records('archive', arch), {('publish-fixture', '1'), ('publish-fixture', '2'),
                                                             ('publish-kept', '1')})
            self.assertFalse(list((self.site / 'rolling' / arch).glob('publish-kept*.rpm')))
            repodata.snapshot((self.bucket / 'rolling' / arch).as_uri(), self.work / 'next' / arch, None)

    def test_incremental_archive_and_rolling_selection(self):
        self.inputs('1', kept=True)
        self.publish()
        old_metadata = {p: p.read_bytes() for p in (self.bucket / 'archive').rglob('repodata/*') if p.is_file() and p.name not in {'repomd.xml', 'repomd.xml.asc'}}
        self.inputs('2')
        self.log.write_text('')
        self.publish()
        self.publish()
        expected = {('publish-fixture', '1'), ('publish-fixture', '2'), ('publish-kept', '1')}
        self.assertEqual(self.records('archive'), expected)
        self.assertEqual(self.records('archive', 'SRPMS'), expected)
        self.assertEqual(self.records('rolling'), {('publish-fixture', '2')})
        self.assertFalse(list((self.site / 'archive').rglob('*.rpm')))
        for path, content in old_metadata.items():
            self.assertEqual(path.read_bytes(), content)
        for operation in self.operations():
            if operation[:2] == ['s3', 'cp'] and operation[2].startswith('s3://'):
                self.assertIn('/repodata/', operation[2])
            if operation[:2] == ['s3', 'cp'] and operation[3].startswith('s3://') and operation[3].endswith('/repomd.xml'):
                dest = operation[3]
                before = self.operations()[:self.operations().index(operation)]
                self.assertTrue(any(op[:2] == ['s3', 'sync'] and op[3] == dest.removesuffix('/repomd.xml') for op in before))
        if shutil.which('dnf5') and os.geteuid() == 0:
            self.dnf('install', 'publish-fixture-1-1')
            self.dnf('upgrade', 'publish-fixture')
            self.assertEqual((self.work / 'root/opt/publish-test/fixture').read_text().strip(), '2')
            self.assertTrue((self.work / 'root/opt/publish-test/kept').exists())

    def dnf(self, *args, signed=False):
        options = ['--setopt=probe.repo_gpgcheck=1', f'--setopt=probe.gpgkey=file://{self.key}.pub'] if signed else []
        return command('dnf5', '-y', f'--installroot={self.work}/root', '--releasever=44',
                       '--disable-repo=*', f'--repofrompath=probe,file://{self.bucket}/archive/x86_64',
                       '--setopt=probe.gpgcheck=0', '--setopt=probe.metadata_expire=0',
                       '--setopt=optional_metadata_types=filelists', *options, *args)

    def test_rolling_snapshot_verifies_index_and_metadata_without_payloads(self):
        from eternal_build.adapters.repodata import snapshot
        self.inputs('1')
        self.publish(signed=True)
        repo = self.bucket / 'rolling/x86_64'
        for rpm in repo.glob('*.rpm'):
            rpm.unlink()
        snapshot(repo.as_uri(), self.work / 'verified', self.key)
        self.assertFalse(list((self.work / 'verified').rglob('*.rpm')))
        data, = (repo / 'repodata').glob('*primary.xml.gz')
        data.write_bytes(b'corrupted')
        with self.assertRaisesRegex(ValueError, 'incorrect metadata checksum'):
            snapshot(repo.as_uri(), self.work / 'damaged', self.key)
        index = repo / 'repodata/repomd.xml'
        index.write_bytes(index.read_bytes() + b' ')
        with self.assertRaises(subprocess.CalledProcessError):
            snapshot(repo.as_uri(), self.work / 'tampered', self.key)

    def test_signed_archive_is_verified_and_resigned(self):
        self.inputs('1')
        self.publish(signed=True)
        old = (self.bucket / 'archive/x86_64/repodata/repomd.xml').read_bytes()
        self.inputs('2')
        self.publish(signed=True)
        index = self.bucket / 'archive/x86_64/repodata/repomd.xml'
        self.assertNotEqual(index.read_bytes(), old)
        home = self.work / 'verify'
        home.mkdir(mode=0o700)
        command('gpg', '--homedir', home, '--batch', '--import', str(self.key) + '.pub')
        command('gpg', '--homedir', home, '--batch', '--verify', str(index) + '.asc', index)
        if shutil.which('dnf5') and os.geteuid() == 0:
            self.dnf('makecache', signed=True)
        self.log.write_text('')
        self.assertIn('without --signing-key', self.publish(success=False).stderr)
        self.assertFalse(any(op[:2] == ['s3', 'sync'] for op in self.operations()))
        index.write_bytes(index.read_bytes() + b'\n')
        self.log.write_text('')
        self.publish(signed=True, success=False)
        self.assertFalse(any(op[:2] == ['s3', 'sync'] for op in self.operations()))

    def test_policy_metadata_and_source_only_history_survive(self):
        self.inputs('1', kept=True)
        self.publish()
        repodata = self.bucket / 'archive/x86_64/repodata'
        group = self.work / 'comps.xml'
        group.write_text('''<comps><group><id>publish-test</id><name>Publication test</name>
<description>Fixture group</description><default>false</default><uservisible>true</uservisible>
<packagelist><packagereq type="mandatory">publish-kept</packagereq></packagelist></group></comps>''')
        advisory = self.work / 'updateinfo.xml'
        advisory.write_text('''<updates><update from="test" status="stable" type="bugfix" version="1">
<id>PUBLISH-TEST-1</id><title>Fixture advisory</title><issued date="2026-11-11 00:00:00"/>
<updated date="2026-11-11 00:00:00"/><description>Fixture advisory</description>
<references/><pkglist><collection short="archive"><name>Archive</name>
<package name="publish-fixture" epoch="0" version="1" release="1" arch="noarch" src="publish-fixture-1-1.src.rpm">
<filename>publish-fixture-1-1.noarch.rpm</filename></package></collection></pkglist></update></updates>''')
        for kind, file in [('group', group), ('updateinfo', advisory)]:
            command('modifyrepo_c', '--mdtype', kind, '--compress-type=gz', file, repodata)
        cache = repodata / 'unused-primary.sqlite'
        cache.write_bytes(b'An unused derived cache')
        cache_record = f'<data type="primary_db"><location href="repodata/{cache.name}"/><checksum type="sha256">{hashlib.sha256(cache.read_bytes()).hexdigest()}</checksum></data>'
        path = repodata / 'repomd.xml'
        path.write_text(path.read_text().replace('</repomd>', cache_record + '</repomd>'))
        self.inputs('2')
        shutil.rmtree(self.packages / 'x86_64/src')
        self.publish()
        self.assertFalse(any('unused-primary.sqlite' in op for command in self.operations() for op in command))
        self.assertFalse((self.site / 'rolling/SRPMS').exists())
        self.assertEqual(self.records('archive', 'SRPMS'), {('publish-fixture', '1'), ('publish-kept', '1')})
        index = ET.parse(repodata / 'repomd.xml')
        for kind, expected in [('group', b'publish-test'), ('updateinfo', b'PUBLISH-TEST-1')]:
            href = index.find(f"{{*}}data[@type='{kind}']/{{*}}location").get('href')
            self.assertIn(expected, gzip.decompress((repodata.parent / href).read_bytes()))

    def test_remote_errors_and_corrupt_metadata_abort_before_upload(self):
        self.inputs('1')
        self.env['AWS_TEST_FAIL'] = '1'
        self.assertIn('AccessDenied', self.publish(success=False).stderr)
        del self.env['AWS_TEST_FAIL']
        orphan = self.bucket / 'archive/x86_64/orphan.rpm'
        orphan.parent.mkdir(parents=True)
        orphan.write_bytes(b'orphan')
        self.publish(success=False)
        orphan.unlink()
        self.publish()
        index = self.bucket / 'archive/x86_64/repodata/repomd.xml'
        original = index.read_bytes()
        index.write_bytes(original.replace(b'<checksum type="sha256">', b'<checksum type="sha256">0', 1))
        self.log.write_text('')
        self.assertIn('incorrect metadata checksum', self.publish(success=False).stderr)
        self.assertFalse(any(op[:2] == ['s3', 'sync'] for op in self.operations()))
        index.write_bytes(original.replace(b'</repomd>', b'<data type="modules"/></repomd>'))
        self.assertIn('unsupported metadata', self.publish(success=False).stderr)
        index.write_bytes(original.replace(b'repodata/', b'repodata/../', 1))
        self.assertIn('unsupported metadata location', self.publish(success=False).stderr)

    def test_metadata_input_cannot_be_deleted_by_output_cleanup(self):
        self.inputs('1')
        old = self.site / 'archive/x86_64/repodata/repomd.xml'
        old.parent.mkdir(parents=True)
        old.write_text('previous snapshot')
        result = subprocess.run([
            ROOT / 'scripts/publish-repo.sh', '--packages', self.packages,
            '--output', self.site, '--archive-release', 'archive',
            '--archive-metadata', self.site / 'archive',
        ], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('must not overlap', result.stderr)
        self.assertEqual(old.read_text(), 'previous snapshot')


if __name__ == '__main__':
    unittest.main()
