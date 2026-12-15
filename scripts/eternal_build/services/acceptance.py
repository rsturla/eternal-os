"""Reuse only verified acceptance against an equivalent sealed RPM set."""

import json
from pathlib import Path
import shutil

from eternal_build.services import artifacts, publication


def inventory(state, arch):
    # Until rpmx reports a test-root lock, every available RPM is a potential
    # input. Ignore regenerated index timestamps, never a provider change.
    return state['baseline'][arch], {
        name: {rpm['file']: rpm['sha256'] for rpm in build['targets'][arch]['rpms']}
        for name, build in state['builds'].items()
    }


def reuse(state, pool: Path, candidate: Path, run: int):
    import yaml

    previous = state['reused_from']
    old = publication.verify_candidate(candidate, previous['tree'], previous['commit'])
    reused: dict[str, list[str]] = {}
    for arch in state['arches']:
        if arch not in old['arches'] or inventory(old, arch) != inventory(state, arch):
            continue
        for package in previous['packages']:
            build = state['builds'][package]
            bundle = pool / f"source-w{build['wave']}-{package}"
            profile = yaml.safe_load((bundle / 'test-profile.yaml').read_bytes())
            if ([repo['id'] for repo in profile['repositories']] != ['eternal']
                    or '@sha256:' not in profile['builder']['image']):
                continue
            source = candidate / 'packages' / package / arch
            record = json.loads((source / 'source-manifest.json').read_bytes())
            # The source manifest binds the recipe (including tests), test
            # profile, rpmx revision, source RPMs and per-arch build locks.
            if (record['source_manifest'] != artifacts.digest(bundle / 'manifest.json')
                    or old['catalog'][package]['hash'] != state['catalog'][package]['hash']):
                continue
            output = pool / f'accepted-{package}-{arch}' / package / arch
            shutil.copytree(source, output)
            record['accepted_by'] = record.get('accepted_by', dict(run=run, repository=old['repositories'][arch]))
            record['acceptance_repository'] = state['repositories'][arch]
            artifacts.write_json(output / 'source-manifest.json', record)
            reused.setdefault(arch, []).append(package)
    return reused
