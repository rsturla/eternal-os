"""Run installed tests against a published generation without producing RPMs."""

import json
from pathlib import Path
import re
import subprocess
import tempfile

from eternal_build.adapters import repository
from eternal_build.evidence import generation
from eternal_build.services import transaction

ROOT = Path(__file__).resolve().parents[3]


def run(args):
    import yaml

    base = args.published.rstrip('/')
    manifest = repository.read_remote(base + '/build-state.json', json.load)
    generation.authenticate(base, manifest)
    if args.commit and manifest['commit'] != args.commit:
        raise ValueError('rolling moved since test selection')
    catalog = transaction.catalog([args.arch])
    packages = sorted(catalog) if args.packages == 'all' else json.loads(args.packages)
    if not packages or not isinstance(packages, list) or set(packages) - catalog.keys():
        raise ValueError('expected all or a nonempty list of known recipes')
    args.output.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        url = base + '/' + args.arch
        repository.run('mergerepo_c', '--repo', url, '--outputdir', root / args.arch,
                       '--no-database', '--nogroups', '--noupdateinfo', '--compress-type=gz')
        rpms = repository.baseline_packages(root / args.arch)
        profile = yaml.safe_load((ROOT / 'profiles/eternal.profile.yaml').read_bytes())
        for repo in profile['repositories']:
            if repo['id'] == 'eternal':
                repo['baseurl'] = root.as_uri() + '/$basearch'
        policy = root / 'profile.yaml'
        policy.write_text(yaml.safe_dump(profile))
        for package in packages:
            target = catalog[package]['targets'][args.arch]
            if not target['has_tests']:
                continue
            subjects = [rpm for rpm in rpms if rpm['source'] in target['sources']]
            releases = {rpm['evr'][2] for rpm in subjects}
            if len(releases) != 1:
                raise ValueError(f'missing or inconsistent published outputs for {package}')
            directory = root / 'subjects' / package
            directory.mkdir(parents=True)
            for rpm in subjects:
                repository.baseline_rpm(rpm, directory)
            command = [ROOT / 'scripts/accept-rpms.py', ROOT / 'packages' / package / 'package.yaml',
                       '--install-dir', directory, '--output', args.output / package,
                       '--arch', args.arch, '--test-profile', policy]
            if match := re.search(r'\+build([0-9]+)$', releases.pop()):
                command.extend(['--build-release', match[1]])
            subprocess.run(command, check=True)
    if manifest != repository.read_remote(base + '/build-state.json', json.load):
        raise ValueError('rolling changed during acceptance')
