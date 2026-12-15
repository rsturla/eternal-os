"""Reuse only verified acceptance against an equivalent sealed RPM set."""

import json
from pathlib import Path
import shutil

from eternal_build.planner.acceptance import fingerprint, inventory, policy
from eternal_build.services import artifacts, publication


def reuse(state, pool: Path, candidate: Path, run: int | None = None):
    import yaml

    if not state.get('reused_from'):
        raise ValueError('previous candidate requires a resumed transaction')
    previous = state['reused_from']
    old = publication.verify_candidate(candidate, previous['tree'], previous['commit'])
    reused: dict[str, list[str]] = {}
    current_policy = policy()
    for arch in state['arches']:
        if arch not in old['arches']:
            continue
        before, after = inventory(old, arch), inventory(state, arch)
        for package in previous['packages']:
            if package not in state['builds'] or package not in state['catalog'] or package not in old['builds']:
                print(f'Test {package}/{arch}: package absent from one transaction')
                continue
            build = state['builds'][package]
            bundle = pool / f"source-w{build['wave']}-{package}"
            profile = yaml.safe_load((bundle / 'test-profile.yaml').read_bytes())
            if ([repo['id'] for repo in profile['repositories']] != ['eternal']
                    or '@sha256:' not in profile['builder']['image']):
                print(f'Test {package}/{arch}: test repositories or builder image are not pinned')
                continue
            source = candidate / 'packages' / package / arch
            record = json.loads((source / 'source-manifest.json').read_bytes())
            # The source manifest binds the recipe (including tests), test
            # profile, rpmx revision, source RPMs and per-arch build locks.
            installed = set(record.get('installed', []))
            binaries = {rpm['file']: rpm['sha256'] for rpm in build['targets'][arch]['rpms']}
            expected = fingerprint(after, installed)
            if record.get('acceptance_policy') != current_policy:
                reason = 'missing or changed execution policy'
            elif record['binaries'] != binaries or record['source_manifest'] != artifacts.digest(bundle / 'manifest.json'):
                reason = 'binary or source descriptor changed'
            elif old['catalog'][package]['hash'] != state['catalog'][package]['hash']:
                reason = 'recipe tests changed'
            elif record.get('acceptance_inputs') != expected or fingerprint(before, installed) != expected:
                reason = 'installed inputs or providers changed'
            else:
                reason = ''
            if reason:
                print(f'Test {package}/{arch}: {reason}')
                continue
            print(f'Reuse {package}/{arch}: matching subject, tests and installed inputs')
            output = pool / f'accepted-{package}-{arch}' / package / arch
            shutil.copytree(source, output)
            record['accepted_by'] = record.get('accepted_by', dict(run=run, repository=old['repositories'][arch]))
            record['acceptance_repository'] = state['repositories'][arch]
            artifacts.write_json(output / 'source-manifest.json', record)
            reused.setdefault(arch, []).append(package)
    return reused
