"""Exercise the accepted-candidate interface without a GitHub or signing credential."""

import argparse
import json
from pathlib import Path
import subprocess
import tempfile
import sys
import unittest

if __package__:
    from .transaction_fixture import ACCEPTANCE_PLAN, acceptance_report, checkpoint, write_acceptance
else:
    from transaction_fixture import ACCEPTANCE_PLAN, acceptance_report, checkpoint, write_acceptance
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.evidence import acceptance
    from eternal_build.services import publication as EXPORT
    from eternal_build.services import artifacts as ARTIFACTS
SHA = 'a' * 40
TREE = 'b' * 40
ARCHES = ('x86_64', 'aarch64')


def candidate_fixture(root, binary=None, source=None, baseline=None, tree=TREE):
    pool = root / 'pool'
    bundle = pool / 'source-w0-probe'
    (bundle / 'src').mkdir(parents=True)
    srpm = bundle / 'src' / (source.name if source else 'probe-1-1.src.rpm')
    srpm.write_bytes(source.read_bytes() if source else b'shared source')
    profile = bundle / 'test-profile.yaml'
    profile.write_text('repositories: []\n')
    ARTIFACTS.write_json(bundle / 'manifest.json', {
        'schema': 2, 'package': 'probe', 'recipe_hash': 'recipe', 'rpmx': (ROOT / '.rpmx-revision').read_text().strip(),
        'sources': [{'file': srpm.name, 'sha256': ARTIFACTS.digest(srpm)}],
        'targets': dict.fromkeys(ARCHES, {'consumed': ['tool']}), 'test_profile': ARTIFACTS.digest(profile),
        'acceptance_policy': ARTIFACTS.acceptance_policy(),
        'acceptance_plans': dict.fromkeys(ARCHES, acceptance.selection(ACCEPTANCE_PLAN)),
    })
    identity = (subprocess.check_output(['rpm', '-qp', '--qf', '%{NAME}\n%{EPOCHNUM}\n%{VERSION}\n%{RELEASE}', str(binary)], text=True).splitlines()
                if binary else ['probe', '0', '1', '1'])
    targets = {}
    for arch in ARCHES:
        accepted = pool / f'accepted-probe-{arch}' / 'probe' / arch
        accepted.mkdir(parents=True)
        rpm = accepted / (binary.name if binary else f'probe-1-1.{arch}.rpm')
        rpm.write_bytes(binary.read_bytes() if binary else arch.encode())
        evidence = accepted / 'acceptance'
        write_acceptance(evidence, arch, rpm)
        ARTIFACTS.write_json(accepted / 'source-manifest.json', {
            'acceptance_evidence': acceptance.receipt(evidence, acceptance.selection(ACCEPTANCE_PLAN), arch),
            'schema': 1, 'package': 'probe', 'arch': arch, 'source_manifest': ARTIFACTS.digest(bundle / 'manifest.json'),
            'consumed': ['tool'], 'binaries': {rpm.name: ARTIFACTS.digest(rpm)}, 'acceptance': 'passed', 'acceptance_repository': arch,
        })
        targets[arch] = {'consumed': ['tool'], 'rpms': [{'file': rpm.name, 'name': identity[0], 'evr': identity[1:], 'sha256': ARTIFACTS.digest(rpm), 'source': 'publish-fixture' if binary else 'probe'}]}
    state = root / 'state.json'
    saved = checkpoint(commit=SHA, wave=1, completed={'probe': 0}, arches=ARCHES)
    saved.update(tree=tree, build_release=100, repositories=dict(zip(ARCHES, ARCHES)))
    if baseline:
        saved['baseline'] = baseline
    for arch, target in targets.items():
        saved['builds']['probe']['targets'][arch].update(target)
    ARTIFACTS.write_json(state, saved)
    candidate = root / 'candidate'
    EXPORT.pack(argparse.Namespace(state=state, artifacts=pool, output=candidate))
    return candidate


class AcceptedCandidate(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.candidate = candidate_fixture(self.root)

    def rewrite(self, path, change):
        value = json.loads(path.read_text())
        change(value)
        ARTIFACTS.write_json(path, value)
        # Recompute the inventory to test semantic checks independently of checksums.
        manifest = json.loads((self.candidate / 'candidate.json').read_text())
        manifest['files'][path.relative_to(self.candidate).as_posix()] = ARTIFACTS.digest(path)
        ARTIFACTS.write_json(self.candidate / 'candidate.json', manifest)

    def test_exact_accepted_candidate_passes(self):
        state = EXPORT.verify_candidate(self.candidate, TREE, SHA)
        self.assertEqual(state['pending'], [])

    def test_export_rechecks_raw_case_coverage_and_definitions(self):
        evidence = self.root / 'pool/accepted-probe-x86_64/probe/x86_64/acceptance'
        report = acceptance_report('x86_64')
        report['tests'][0]['name'] = 'other'
        ARTIFACTS.write_json(evidence / 'results.json', report)
        args = argparse.Namespace(state=self.root / 'state.json', artifacts=self.root / 'pool',
                                  output=self.root / 'export')
        with self.assertRaisesRegex(ValueError, 'expected acceptance cases'):
            EXPORT.stage(args)
        plan = {'cells': [{'id': '', 'tests': [{'name': 'smoke', 'argv': ['true']}]}]}
        ARTIFACTS.write_json(evidence / 'plan.json', {'plan': plan})
        with self.assertRaisesRegex(ValueError, 'definitions differ'):
            EXPORT.stage(args)

    def test_acceptance_lock_must_cover_the_actual_package_bytes(self):
        path = self.candidate / 'packages/probe/aarch64/source-manifest.json'
        def substitute(data):
            package = data['acceptance_evidence']['roots'][0]['packages'][0]
            package['checksum'] = 'sha512:' + 'f' * 128

        self.rewrite(path, substitute)
        with self.assertRaisesRegex(ValueError, 'no accepted binary'):
            EXPORT.verify_candidate(self.candidate, TREE)

    def test_replay_ignores_attempt_specific_logs_and_binds_installed_inputs(self):
        path = self.candidate / 'packages/probe/aarch64/source-manifest.json'
        record = json.loads(path.read_bytes())
        original = acceptance.replay_digest(record)
        evidence = record['acceptance_evidence']
        evidence['report'] = 'd' * 64
        root = evidence['roots'][0]
        root['lock'] = 'e' * 64
        self.assertEqual(original, acceptance.replay_digest(record))
        root['packages'][0]['checksum'] = 'sha512:' + 'd' * 128
        self.assertNotEqual(original, acceptance.replay_digest(record))

    def test_relocated_export_rejects_changed_test_provider(self):
        pool = self.root / 'pool'
        other = self.root / 'relocated'
        pool.rename(other)
        args = argparse.Namespace(state=self.root / 'state.json', artifacts=other,
                                  output=self.root / 'repacked')
        EXPORT.stage(args)
        lock = next((other / 'accepted-probe-x86_64').rglob('root.lock.yaml'))
        data = json.loads(lock.read_bytes())
        data['packages']['x86_64'].append(dict(data['packages']['x86_64'][0], name='other'))
        ARTIFACTS.write_json(lock, data)
        args.output = self.root / 'tampered'
        with self.assertRaisesRegex(ValueError, 'differs from the worker report'):
            EXPORT.stage(args)

    def test_repacked_candidate_cannot_drop_or_swap_native_cases(self):
        path = self.candidate / 'packages/probe/aarch64/source-manifest.json'
        self.rewrite(path, lambda data: data['acceptance_evidence']['tests'][0].update(execution_arch='x86_64'))
        with self.assertRaisesRegex(ValueError, 'did not pass natively'):
            EXPORT.verify_candidate(self.candidate, TREE)
        self.rewrite(path, lambda data: data.pop('acceptance_evidence'))
        with self.assertRaisesRegex(ValueError, 'invalid acceptance evidence'):
            EXPORT.verify_candidate(self.candidate, TREE)

    def test_legacy_transaction_cannot_be_staged_or_promoted(self):
        path = self.candidate / 'state.json'
        self.rewrite(path, lambda state: state.update(schema=1))
        with self.assertRaisesRegex(ValueError, 'incompatible transaction fingerprints'):
            EXPORT.stage(argparse.Namespace(state=path))
        with self.assertRaisesRegex(ValueError, 'incompatible transaction fingerprints'):
            EXPORT.verify_candidate(self.candidate, TREE)

    def test_locked_binary_names_are_bound_to_the_candidate(self):
        path = self.candidate / 'packages/build-state.json'
        self.rewrite(path, lambda data: data.update(locked={'probe': {'x86_64': {'tool': ['other']}}}))
        with self.assertRaisesRegex(ValueError, 'published locks'):
            EXPORT.verify_candidate(self.candidate, TREE)
        self.rewrite(self.candidate / 'state.json',
                     lambda data: data['builds']['probe']['targets']['x86_64'].update(locked={'tool': ['other']}))
        with self.assertRaisesRegex(ValueError, 'candidate locked'):
            EXPORT.verify_candidate(self.candidate, TREE)

    def test_cannot_sign_candidate_chosen_hashes_or_release(self):
        path = self.candidate / 'packages/build-state.json'
        for key, value in [('hashes', {'probe': 'wrong'}), ('schema', 99), ('build_release', 1000), ('extra', {})]:
            original = json.loads(path.read_text())
            self.rewrite(path, lambda data: data.update({key: value}))
            with self.assertRaisesRegex(ValueError, 'publication metadata'):
                EXPORT.verify_candidate(self.candidate, TREE)
            self.rewrite(path, lambda data: (data.clear(), data.update(original)))

    def test_published_inputs_must_match_the_accepted_build(self):
        path = self.candidate / 'packages/build-state.json'
        self.rewrite(path, lambda data: data['consumed']['probe'].update(aarch64=[]))
        with self.assertRaisesRegex(ValueError, 'published inputs'):
            EXPORT.verify_candidate(self.candidate, TREE)

    def test_planner_inputs_must_match_the_source_bundle(self):
        path = self.candidate / 'state.json'
        self.rewrite(path, lambda data: data['builds']['probe']['targets']['x86_64'].update(consumed=[]))
        with self.assertRaisesRegex(ValueError, 'consumed inputs'):
            EXPORT.verify_candidate(self.candidate, TREE)

    def test_rebase_keeps_tree_identity_but_unrelated_tree_or_producer_is_rejected(self):
        EXPORT.verify_candidate(self.candidate, TREE, SHA)
        for tree, sha in [('c' * 40, SHA), (TREE, 'c' * 40)]:
            with self.assertRaisesRegex(ValueError, 'identity differs'):
                EXPORT.verify_candidate(self.candidate, tree, sha)

    def test_changed_bytes_and_uninventoried_files_are_rejected(self):
        rpm = next((self.candidate / 'packages/probe/x86_64').glob('*.rpm'))
        original = rpm.read_bytes()
        rpm.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            EXPORT.verify_candidate(self.candidate, TREE)
        rpm.write_bytes(original)
        (self.candidate / 'extra.rpm').write_bytes(b'not accepted')
        with self.assertRaisesRegex(ValueError, 'inventory differs'):
            EXPORT.verify_candidate(self.candidate, TREE)

    def test_another_acceptance_repository_and_failed_tests_are_rejected(self):
        receipt = self.candidate / 'packages/probe/aarch64/source-manifest.json'
        self.rewrite(receipt, lambda data: data.update(acceptance_repository='another repository'))
        with self.assertRaisesRegex(ValueError, 'acceptance or binary identity differs'):
            EXPORT.verify_candidate(self.candidate, TREE)
        self.rewrite(receipt, lambda data: data.update(acceptance_repository='aarch64', acceptance='failed'))
        with self.assertRaisesRegex(ValueError, 'acceptance did not pass'):
            EXPORT.verify_candidate(self.candidate, TREE)

    def test_inventory_cannot_authorize_extra_packages_or_sources(self):
        for relative in ['other/x86_64/extra.rpm', 'probe/src/extra.src.rpm',
                         'probe/extra.rpm', 'probe/x86_64/extra.json']:
            with self.subTest(relative=relative):
                path = self.candidate / 'packages' / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'unaccepted')
                inventory = self.candidate / 'candidate.json'
                original = inventory.read_bytes()
                manifest = json.loads(original)
                manifest['files'][path.relative_to(self.candidate).as_posix()] = ARTIFACTS.digest(path)
                ARTIFACTS.write_json(inventory, manifest)
                with self.assertRaisesRegex(ValueError, 'package set differs|unexpected candidate'):
                    EXPORT.verify_candidate(self.candidate, TREE)
                inventory.write_bytes(original)
                path.unlink()
                if relative.startswith('other/'):
                    path.parent.rmdir()
                    path.parent.parent.rmdir()

    def test_candidate_recipe_must_match_the_planner(self):
        self.rewrite(self.candidate / 'state.json', lambda state: state['catalog']['probe'].update(hash='changed'))
        with self.assertRaisesRegex(ValueError, 'source recipe differs'):
            EXPORT.verify_candidate(self.candidate, TREE)

    def test_source_target_cannot_omit_an_architecture(self):
        manifest = self.candidate / 'packages/probe/manifest.json'
        self.rewrite(manifest, lambda data: data['targets'].pop('aarch64'))
        with self.assertRaisesRegex(ValueError, 'source targets differ'):
            EXPORT.verify_candidate(self.candidate, TREE)


if __name__ == '__main__':
    unittest.main()
