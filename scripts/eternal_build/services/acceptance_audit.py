"""Compare two complete candidates without granting permission to skip tests."""

import json
from pathlib import Path
import platform
import re

from eternal_build.adapters.storage import read_json, write
from eternal_build.domain.requests import Accept
from eternal_build.evidence import acceptance as evidence
from eternal_build.planner.inputs import CHECKPOINT_INPUTS, entries, git
from eternal_build.services import artifacts
from eternal_build.planner import acceptance
from eternal_build.services.publication import verify_candidate


def collect(directory: Path, tree: str) -> dict[tuple[str, str], acceptance.Inputs]:
    state = verify_candidate(directory, tree)
    targets = {}
    for name in sorted(state['builds']):
        root = directory / 'packages' / name
        manifest = read_json(root / 'manifest.json')
        for arch in state['arches']:
            receipt = read_json(root / arch / 'source-manifest.json')
            targets[name, arch] = acceptance.inputs(manifest, receipt)
    return targets


def report(args) -> None:
    before = collect(args.before, args.before_tree)
    after = collect(args.after, args.after_tree)
    decisions = []
    for (name, arch), target in after.items():
        reasons = acceptance.compare(before.get((name, arch)), target)
        if not target.definition['cases']:
            action = 'not-required'
        else:
            action = 'retest' if reasons else 'equivalent'
        decisions.append({'package': name, 'arch': arch, 'action': action,
                          'cases': len(target.definition['cases']), 'reasons': reasons})
    print(json.dumps({'schema': 'acceptance-audit/v1', 'decisions': decisions}, sort_keys=True))


def retest(args) -> None:
    """Rehearse a single installed-test edit. Preserve the original candidate."""
    root = artifacts.ROOT
    arch = platform.machine()
    state = verify_candidate(args.candidate, args.tree)
    if (not re.fullmatch('[0-9a-f]{40}', args.tree) or args.package not in state['builds']
            or arch not in state['arches']):
        raise ValueError('expected a verified native subject and Git tree')
    recipe = f'packages/{args.package}/package.yaml'
    paths = ('packages', *CHECKPOINT_INPUTS)
    changes = list(entries(git(root, 'diff', '--name-only', '-z', args.tree, '--', *paths)))
    if (changes != [recipe] or (root / recipe).is_symlink()
            or git(root, 'ls-files', '--others', '--exclude-standard', '--', *paths)
            or not acceptance.installed_test_edit(git(root, 'show', f'{args.tree}:{recipe}'),
                                                  (root / recipe).read_bytes())):
        raise ValueError('expected only an installed-test edit')
    packages = args.candidate / 'packages'
    bundle = packages / args.package
    manifest = artifacts.load_bundle(bundle)
    if manifest.get('acceptance_policy') != artifacts.acceptance_policy():
        raise ValueError('test execution policy changed')
    record = read_json(bundle / arch / 'source-manifest.json')
    repo = args.repository / arch
    artifacts.verify_file(repo / 'repodata/repomd.xml', state['repositories'][arch])
    subjects = [repo / name for name in record['binaries']]
    for subject in subjects:
        artifacts.verify_file(subject, record['binaries'][subject.name])
    recipe_digest = artifacts.digest(root / recipe)
    args.output.mkdir(parents=True)
    directory = args.output / 'acceptance'
    artifacts.installed_tests(Accept(bundle=bundle, binaries=packages, repository=args.repository,
                                     arch=arch, output=args.output), manifest, directory)
    plan = evidence.selection(read_json(directory / 'plan.json')['plan'])
    if not plan['cases'] or plan == manifest['acceptance_plans'][arch]:
        raise ValueError('expected a changed required test plan')
    receipt = evidence.receipt(directory, plan, arch)
    evidence.verify({'acceptance': 'passed', 'acceptance_evidence': receipt}, plan, arch, subjects)
    artifacts.verify_file(root / recipe, recipe_digest)
    artifacts.verify_file(repo / 'repodata/repomd.xml', state['repositories'][arch])
    for subject in subjects:
        artifacts.verify_file(subject, record['binaries'][subject.name])
    write(args.output / 'retest.json', {
        'schema': 'staging-retest/v1', 'package': args.package, 'arch': arch,
        'source_manifest': record['source_manifest'], 'binaries': record['binaries'],
        'recipe': recipe_digest, 'repository': state['repositories'][arch],
        'plan': plan, 'evidence': receipt,
    })
