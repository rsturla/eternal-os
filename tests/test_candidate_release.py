"""Exercise the accepted-candidate interface without a GitHub or signing credential."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import sys
import unittest

if __package__:
    from .transaction_fixture import checkpoint
else:
    from transaction_fixture import checkpoint
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
    from eternal_build.services import acceptance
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
    profile.write_text('repositories: [{id: eternal}]\nbuilder: {image: "fedora@sha256:' + 'a' * 64 + '"}\n')
    ARTIFACTS.write_json(bundle / 'manifest.json', {
        'schema': 2, 'package': 'probe', 'recipe_hash': 'recipe', 'rpmx': (ROOT / '.rpmx-revision').read_text().strip(),
        'sources': [{'file': srpm.name, 'sha256': ARTIFACTS.digest(srpm)}],
        'targets': dict.fromkeys(ARCHES, {'consumed': ['tool']}), 'test_profile': ARTIFACTS.digest(profile),
        'has_tests': dict.fromkeys(ARCHES, True),
    })
    identity = (subprocess.check_output(['rpm', '-qp', '--qf', '%{NAME}\n%{EPOCHNUM}\n%{VERSION}\n%{RELEASE}', str(binary)], text=True).splitlines()
                if binary else ['probe', '0', '1', '1'])
    state = root / 'state.json'
    saved = checkpoint(commit=SHA, wave=1, completed={'probe': 0}, arches=ARCHES)
    saved.update(tree=tree, build_release=100, repositories=dict(zip(ARCHES, ARCHES)))
    if baseline:
        saved['baseline'] = baseline
    for arch in ARCHES:
        accepted = pool / f'accepted-probe-{arch}' / 'probe' / arch
        accepted.mkdir(parents=True)
        rpm = accepted / (binary.name if binary else f'probe-1-1.{arch}.rpm')
        rpm.write_bytes(binary.read_bytes() if binary else arch.encode())
        checksum = ARTIFACTS.digest(rpm)
        target = saved['builds']['probe']['targets'][arch]
        target.update(consumed=['tool'], rpms=[{
            'file': rpm.name, 'name': identity[0], 'evr': identity[1:], 'sha256': checksum,
            'source': 'publish-fixture' if binary else 'probe',
        }])
        ARTIFACTS.write_json(accepted / 'source-manifest.json', {
            'schema': 1, 'package': 'probe', 'arch': arch, 'source_manifest': ARTIFACTS.digest(bundle / 'manifest.json'),
            'acceptance_policy': acceptance.policy(),
            'acceptance_inputs': acceptance.fingerprint(acceptance.inventory(saved, arch), set()),
            'consumed': ['tool'], 'binaries': {rpm.name: checksum}, 'acceptance': 'passed', 'acceptance_repository': arch,
        })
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

    def reuse_inputs(self):
        state = EXPORT.verify_candidate(self.candidate, TREE, SHA)
        state['reused_from'] = dict(commit=SHA, tree=TREE, packages=['probe'])
        state['repositories'] = dict.fromkeys(ARCHES, 'new-index')
        pool = self.root / 'restored'
        shutil.copytree(self.root / 'pool/source-w0-probe', pool / 'source-w0-probe')
        return state, pool

    def test_reuse_survives_new_indexes_and_preserves_original_receipt(self):
        state, pool = self.reuse_inputs()
        reused = acceptance.reuse(state, pool, self.candidate, 42)
        self.assertEqual(reused, dict.fromkeys(ARCHES, ['probe']))
        path = pool / 'accepted-probe-x86_64/probe/x86_64/source-manifest.json'
        record = json.loads(path.read_bytes())
        self.assertEqual(record['accepted_by'], dict(run=42, repository='x86_64'))
        self.assertEqual(record['acceptance_repository'], 'new-index')
        ARTIFACTS.write_json(self.root / 'state.json', state)
        output = self.root / 'repacked'
        EXPORT.pack(argparse.Namespace(state=self.root / 'state.json', artifacts=pool, output=output))
        EXPORT.verify_candidate(output, TREE, SHA)

    def test_resumed_transaction_requires_acceptance_inputs(self):
        state, _ = self.reuse_inputs()
        with self.assertRaisesRegex(ValueError, 'missing acceptance inputs'):
            EXPORT.check_acceptance(state, 'x86_64', {})

    def test_stale_receipt_cannot_be_rebound_to_changed_inputs(self):
        state, pool = self.reuse_inputs()
        acceptance.reuse(state, pool, self.candidate, 42)
        state['baseline']['aarch64'].append(dict(name='provider', checksum='changed'))
        ARTIFACTS.write_json(self.root / 'state.json', state)
        with self.assertRaisesRegex(ValueError, 'stale acceptance'):
            EXPORT.pack(argparse.Namespace(state=self.root / 'state.json', artifacts=pool, output=self.root / 'stale'))

    def test_changed_provider_retests_only_affected_architecture(self):
        state, pool = self.reuse_inputs()
        state['baseline']['aarch64'].append({'checksum': 'changed'})
        self.assertEqual(acceptance.reuse(state, pool, self.candidate, 42), {'x86_64': ['probe']})

    def test_changed_bytes_or_recipe_cannot_reuse_acceptance(self):
        state, pool = self.reuse_inputs()
        state['builds']['probe']['targets']['aarch64']['rpms'][0]['sha256'] = 'b' * 64
        self.assertNotIn('aarch64', acceptance.reuse(state, pool, self.candidate, 42))
        state['catalog']['probe']['hash'] = 'new-tests'
        self.assertEqual(acceptance.reuse(state, pool, self.candidate, 42), {})

    def test_changed_profile_cannot_reuse_acceptance(self):
        state, pool = self.reuse_inputs()
        manifest = pool / 'source-w0-probe/manifest.json'
        ARTIFACTS.write_json(manifest, dict(json.loads(manifest.read_bytes()), test_profile='changed'))
        self.assertEqual(acceptance.reuse(state, pool, self.candidate, 42), {})

    def test_receipt_excludes_replaced_family_and_keeps_unrelated_rpms(self):
        kept = dict(source='other', name='other', checksum='kept')
        replaced = dict(source='probe', name='old-subpackage', checksum='old')
        baseline = {arch: [kept, replaced] for arch in ARCHES}
        candidate = candidate_fixture(self.root / 'replacement', baseline=baseline)
        state = EXPORT.verify_candidate(candidate, TREE, SHA)
        for arch in ARCHES:
            current = state['builds']['probe']['targets'][arch]['rpms']
            record = json.loads((candidate / 'packages/probe' / arch / 'source-manifest.json').read_bytes())
            self.assertEqual(record['acceptance_inputs'], acceptance.fingerprint([kept, *current], set()))

    def test_exact_accepted_candidate_passes(self):
        state = EXPORT.verify_candidate(self.candidate, TREE, SHA)
        self.assertEqual(state['pending'], [])

    def test_legacy_transaction_cannot_be_staged_or_promoted(self):
        path = self.candidate / 'state.json'
        self.rewrite(path, lambda state: state.update(schema=2))
        with self.assertRaisesRegex(ValueError, 'incompatible transaction schema'):
            EXPORT.stage(argparse.Namespace(state=path))
        with self.assertRaisesRegex(ValueError, 'incompatible transaction schema'):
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

    def test_changed_tool_pin_must_match_candidate_and_every_source(self):
        pin = 'e' * 40
        path = self.candidate / 'candidate.json'
        ARTIFACTS.write_json(path, dict(json.loads(path.read_text()), rpmx=pin))
        with self.assertRaisesRegex(ValueError, 'identity differs'):
            EXPORT.verify_candidate(self.candidate, TREE, SHA)
        with self.assertRaisesRegex(ValueError, 'another rpmx'):
            EXPORT.verify_candidate(self.candidate, TREE, SHA, rpmx=pin)

        bundle = self.candidate / 'packages/probe'
        manifest = bundle / 'manifest.json'
        self.rewrite(manifest, lambda data: data.update(rpmx=pin))
        for arch in ARCHES:
            self.rewrite(bundle / arch / 'source-manifest.json',
                         lambda data: data.update(source_manifest=ARTIFACTS.digest(manifest)))
        EXPORT.verify_candidate(self.candidate, TREE, SHA, rpmx=pin)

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
