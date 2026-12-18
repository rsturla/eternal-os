"""Select the final transaction and stage its tested artifacts for publication."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import urllib.parse

from eternal_build.adapters.storage import load_state
from eternal_build.adapters import filtering, repodata, repository as repo
from eternal_build.evidence import generation, seed
from eternal_build.planner import acceptance, graph
from eternal_build.domain.requests import Collect, Export, Release, Verify
from eternal_build.services import artifacts

ROOT = Path(__file__).resolve().parents[3]


def collect(args: Collect) -> None:
    states = [(int(path.parent.name.removeprefix('transaction-w')), path)
              for path in args.states.glob('transaction-w*/state.json')]
    if not states:
        raise ValueError('no transaction state was uploaded')
    _, latest = max(states)
    state = load_state(latest)
    if state['pending']:
        raise ValueError(f'unfinished rebuild closure: {state["pending"]}')
    shutil.copytree(latest.parent, args.output)
    matrix = [{'package': package, 'arch': arch, 'wave': build['wave'],
               'runner': 'ubuntu-26.04-arm' if arch == 'aarch64' else 'ubuntu-26.04'}
              for package, build in sorted(state['builds'].items())
              for arch in state.get('arches', ('x86_64', 'aarch64'))]
    print(json.dumps({'matrix': matrix, 'packages': sorted(state['builds'])}, separators=(',', ':')))


def check_acceptance(state, arch, record):
    if state.get('reused_from') and 'acceptance_inputs' not in record:
        raise ValueError('missing acceptance inputs for resumed transaction')
    if 'accepted_by' in record and record.get('acceptance_policy') != acceptance.policy():
        raise ValueError('stale acceptance policy')
    if 'accepted_by' in record or 'acceptance_inputs' in record:
        expected = acceptance.fingerprint(acceptance.inventory(state, arch), set(record.get('installed', [])))
        if record.get('acceptance_inputs') != expected:
            raise ValueError('stale acceptance inputs')


def stage(args: Export) -> None:
    state = load_state(args.state)
    if state['pending'] or not state.get('repositories'):
        raise ValueError('transaction has not reached acceptance')
    for package, build in state['builds'].items():
        bundle = args.artifacts / f'source-w{build["wave"]}-{package}'
        for arch in state.get('arches', ('x86_64', 'aarch64')):
            source = args.artifacts / f'accepted-{package}-{arch}' / package / arch
            record = json.loads((source / 'source-manifest.json').read_text())
            check_acceptance(state, arch, record)
            if record.get('acceptance_repository') != state['repositories'][arch]:
                raise ValueError('acceptance used another repository generation')
            destination = args.output / package / arch
            destination.mkdir(parents=True)
            for name in [*record['binaries'], 'source-manifest.json']:
                if Path(name).name != name:
                    raise ValueError('invalid accepted filename')
                shutil.copy2(source / name, destination / name)
        artifacts.verify(Verify(bundle=bundle, output=args.output), recipe=state['catalog'][package])
    artifacts.write_json(args.output / 'build-state.json', publication_state(state))


def publication_state(state):
    published = dict(graph.input_history(state).get('hashes', {}))
    published.update({package: state['catalog'][package]['hash'] for package in state['builds']})
    return {
        'schema': 1, 'commit': state['commit'], 'hashes': published,
        'build_release': state['build_release'] + state['wave'],
        'consumed': graph.published_inputs(state),
        'locked': graph.published_locks(state),
    }


def pool(args: Export) -> None:
    """Carry only the latest canonical binaries into the next wave."""
    state = load_state(args.state)
    for package, build in state['builds'].items():
        for arch in graph.architectures(state):
            source = repo.binary_directory(args.artifacts, package, arch, build['wave'])
            record = repo.checked_binaries(source, package, arch)
            if set(record['binaries']) != {rpm['file'] for rpm in build['targets'][arch]['rpms']}:
                raise ValueError(f'candidate files differ from transaction: {source}')
            destination = args.output / source.relative_to(args.artifacts)
            destination.mkdir(parents=True)
            for rpm in build['targets'][arch]['rpms']:
                if record['binaries'].get(rpm['file']) != rpm['sha256']:
                    raise ValueError(f'candidate differs from transaction: {source}')
                shutil.copy2(source / rpm['file'], destination / rpm['file'])
            shutil.copy2(source / 'source-manifest.json', destination / 'source-manifest.json')


def pack(args: Export) -> None:
    """Export only the final, accepted package bytes and their source records."""
    packages = args.output / 'packages'
    stage(Export(state=args.state, artifacts=args.artifacts, output=packages))
    state = load_state(args.state)
    if not state['builds'] or not state.get('tree'):
        raise ValueError('candidate has no completed builds or source tree identity')
    for package, build in state['builds'].items():
        source = args.artifacts / f'source-w{build["wave"]}-{package}'
        for name in ('manifest.json', 'test-profile.yaml'):
            shutil.copy2(source / name, packages / package / name)
    shutil.copy2(args.state, args.output / 'state.json')
    artifacts.write_json(args.output / 'candidate.json', {
        'schema': 1, 'commit': state['commit'], 'tree': state['tree'],
        **({'inputs': int(os.environ['ACCEPTANCE_RUN'])} if os.getenv('ACCEPTANCE_RUN') else {}),
        'rpmx': (ROOT / '.rpmx-revision').read_text().strip(),
        'files': {path.relative_to(args.output).as_posix(): artifacts.digest(path)
                  for path in sorted(args.output.rglob('*')) if path.is_file()},
    })


def verify_candidate(directory, tree, source_sha=None, *, rpmx=None):
    """Validate a portable accepted candidate before any signing or publication."""
    candidate = json.loads((directory / 'candidate.json').read_text())
    state = load_state(directory / 'state.json')
    if (candidate.get('schema') != 1 or candidate.get('tree') != tree
            or state.get('tree') != tree or candidate.get('commit') != state.get('commit')
            or (source_sha and candidate['commit'] != source_sha)
            or candidate.get('rpmx') != (rpmx or (ROOT / '.rpmx-revision').read_text().strip())
            or state.get('pending') or not state.get('builds')
            or not state.get('arches') or set(state['arches']) - {'x86_64', 'aarch64'}
            or set(state.get('repositories', {})) != set(state['arches'])):
        raise ValueError('candidate source, tool or acceptance identity differs')
    actual = set()
    for path in directory.rglob('*'):
        if path.is_symlink():
            raise ValueError('candidate contains a symbolic link')
        if path.is_file() and path != directory / 'candidate.json':
            actual.add(path.relative_to(directory).as_posix())
    if actual != set(candidate['files']):
        raise ValueError('candidate file inventory differs')
    for name, expected in candidate['files'].items():
        path = directory / name
        if not path.resolve().is_relative_to(directory.resolve()):
            raise ValueError('unsafe candidate filename')
        artifacts.verify_file(path, expected)
    packages = directory / 'packages'
    if {path.name for path in packages.iterdir()} != {*state['builds'], 'build-state.json'}:
        raise ValueError('candidate package set differs from completed builds')
    for package, build in state['builds'].items():
        if Path(package).name != package or package in ('.', '..'):
            raise ValueError('invalid candidate package')
        bundle = directory / 'packages' / package
        data = artifacts.load_bundle(bundle, rpmx=rpmx)
        if data['package'] != package or set(data['targets']) != set(state['arches']):
            raise ValueError('candidate source targets differ')
        if data['recipe_hash'] != build.get('built_recipe', state['catalog'][package]['hash']):
            raise ValueError('source recipe differs from the completed build')
        expected = {*state['arches'], 'src', 'manifest.json', 'test-profile.yaml'}
        if {path.name for path in bundle.iterdir()} != expected:
            raise ValueError('unexpected candidate package files')
        if {path.name for path in (bundle / 'src').iterdir()} != {source['file'] for source in data['sources']}:
            raise ValueError('unexpected candidate source files')
        artifacts.verify(Verify(bundle=bundle, output=packages), recipe=state['catalog'][package], rpmx=rpmx)
        for arch in state['arches']:
            record = json.loads((bundle / arch / 'source-manifest.json').read_text())
            check_acceptance(state, arch, record)
            consumed = build['targets'][arch]['consumed']
            target = build['targets'][arch]
            if any(('locked' in target) != ('locked' in other) or target.get('locked') != other.get('locked')
                   for other in (data['targets'][arch], record)):
                raise ValueError('candidate locked RPMs differ from the source lock')
            if consumed != data['targets'][arch]['consumed'] or consumed != record['consumed']:
                raise ValueError('candidate consumed inputs differ from the source lock')
            expected = {rpm['file']: rpm['sha256'] for rpm in build['targets'][arch]['rpms']}
            if ({path.name for path in (bundle / arch).iterdir()} != {*expected, 'source-manifest.json'}
                    or any(name.endswith('.src.rpm') for name in expected)):
                raise ValueError('unexpected candidate binary files')
            if (record['binaries'] != expected
                    or record.get('acceptance_repository') != state['repositories'][arch]):
                raise ValueError('candidate acceptance or binary identity differs')
    publication = json.loads((packages / 'build-state.json').read_text())
    expected = publication_state(state)
    if publication.get('locked', {}) != expected['locked']:
        raise ValueError('published locks differ from the accepted transaction')
    if publication.get('consumed') != expected['consumed']:
        raise ValueError('published inputs differ from the accepted transaction')
    if publication != expected:
        raise ValueError('publication metadata differs from the verified transaction')
    return state


def rpm_content(path):
    """The immutable header binds package metadata and the payload checksum."""
    identity = subprocess.check_output(['rpm', '-qp', '--qf', '%{SHA256HEADER}', str(path)], text=True)
    if not re.fullmatch('[0-9a-f]{64}', identity):
        raise ValueError('RPM has no immutable header digest')
    return identity


def check_unsigned_retry(path: Path, checksum: str) -> None:
    """Keep the accepted local bytes. Unsigned metadata cannot authorize a substitution."""
    algorithm, _, expected = checksum.partition(':')
    if algorithm not in ('sha256', 'sha512') or repo.digest(path, algorithm) != expected:
        raise ValueError('published RPM identity already has different content')


def prepare_release(args: Release, *, revision='HEAD') -> None:
    """Stage accepted RPMs and unchanged baseline packages without a build."""
    commit = subprocess.check_output(['git', '-C', ROOT, 'rev-parse', revision], text=True).strip()
    tree = subprocess.check_output(['git', '-C', ROOT, 'rev-parse', revision + '^{tree}'], text=True).strip()
    state = verify_candidate(args.candidate, tree, args.source_sha)
    if set(state['arches']) != set(graph.ARCHES):
        raise ValueError('release requires every production architecture')
    approved = seed.release_pins(ROOT, tree, state['builds'])
    seeds = seed.verify_release(state, args.candidate / 'packages', approved)
    if args.output.exists():
        raise ValueError('release destination must be a new directory')
    replaced = {rpm['source'] for build in state['builds'].values()
                for target in build['targets'].values() for rpm in target['rpms']}
    base = args.base_url.rstrip('/') + '/rolling'
    incremental = args.incremental
    prior = {}
    if incremental:
        prior = repo.read_remote(base + '/build-state.json', json.load)
        if 'signature' in prior or 'evidence' in prior:
            if not args.signing_key or not isinstance(prior.get('evidence'), dict) or not prior.get('signature'):
                raise ValueError('signed baseline requires a signing key and complete evidence')
            body = dict(prior)
            detached = body.pop('signature')
            generation.signature(generation.canonical(body), args.signing_key.read_bytes(), detached)
        elif args.signing_key:
            # First signed release must inspect retained packages itself.
            incremental = False
    published = {}
    unchanged = {}
    retained = set()
    with tempfile.TemporaryDirectory(prefix='eternal-release-') as temporary:
        scratch = Path(temporary)
        def snapshot(arch):
            directory = scratch / 'metadata' / arch
            url = base + '/' + arch
            if incremental:
                repodata.snapshot(url, directory, args.signing_key)
            else:
                repo.run('mergerepo_c', '--repo', url, '--outputdir', directory,
                         '--no-database', '--nogroups', '--noupdateinfo', '--compress-type=gz')
            return directory

        # Preserve the baseline outside the candidate's replaced source families.
        for arch in state['arches']:
            baseline = repo.baseline_packages(snapshot(arch))
            if incremental:
                for entry in baseline:
                    entry['url'] = base + '/' + arch + '/' + entry['url']
                if args.signing_key:
                    records = generation.read_index(base, arch, prior['evidence'][arch], baseline)
                    unchanged[arch] = [rpm for rpm in records if rpm['source'] not in replaced]
            for name in seeds:
                seed.require_absent(name, {arch: baseline})
            published[arch] = baseline
            identity = lambda entries: sorted((e['name'], e['source'], e['checksum'])
                                              for e in entries if e['source'] not in replaced)
            if identity(baseline) != identity(state['baseline'][arch]):
                raise ValueError('published baseline moved; refresh the candidate before release')
        shutil.copytree(args.candidate / 'packages', args.output)
        if incremental and filtering.replacements(args.output) != replaced:
            raise ValueError('candidate source families differ from RPM headers')
        downloads = scratch / 'downloads'
        downloads.mkdir()
        for package, build in state['builds'].items():
            for arch, target in build['targets'].items():
                for rpm in target['rpms']:
                    existing = [entry for entry in published[arch]
                                if (entry['name'], entry['evr']) == (rpm['name'], rpm['evr'])]
                    if existing:
                        destination = args.output / package / arch / rpm['file']
                        if not args.signing_key:
                            check_unsigned_retry(destination, existing[0]['checksum'])
                            continue
                        original = repo.baseline_rpm(existing[0], downloads)
                        if rpm_content(original) != rpm_content(destination):
                            raise ValueError('published RPM identity already has different content')
                        shutil.copy2(original, destination)
                        retained.add(destination)
        for arch in state['arches']:
            # Accepted file URLs may refer to a different worker. Use the
            # verified parent above for the actual bytes.
            for entry in published[arch]:
                if not incremental and entry['source'] not in replaced:
                    source = repo.baseline_rpm(entry, downloads)
                    destination = args.output / '_baseline' / arch / source.name
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, destination)
                    retained.add(destination)
        for entry in repo.primary(snapshot('SRPMS')):
            location = entry.find('{*}location')
            origin = location.get('{http://www.w3.org/XML/1998/namespace}base', base + '/SRPMS')
            url = urllib.parse.urljoin(origin.rstrip('/') + '/', location.get('href'))
            checksum = entry.find('{*}checksum')
            name = Path(urllib.parse.unquote(urllib.parse.urlparse(url).path)).name
            if not name.endswith('.src.rpm'):
                raise ValueError('invalid published source RPM filename')
            if entry.findtext('{*}name') in replaced:
                matches = [path for path in args.output.glob('*/src/*.src.rpm') if path.name == name]
                if not matches:
                    continue
                destination, = matches
                if not args.signing_key:
                    check_unsigned_retry(destination, f'{checksum.get("type")}:{checksum.text}')
                    continue
            elif incremental:
                continue
            else:
                destination = args.output / '_baseline' / 'src' / name
            source = repo.baseline_rpm({'url': url, 'checksum': f'{checksum.get("type")}:{checksum.text}'}, downloads)
            if destination.exists() and rpm_content(source) != rpm_content(destination):
                raise ValueError('published source RPM identity already has different content')
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
            retained.add(destination)
        if incremental:
            shutil.copytree(scratch / 'metadata', args.output / '.rolling')
    if args.signing_key:
        for rpm in sorted(args.output.rglob('*.rpm')):
            if rpm not in retained:
                subprocess.run([os.environ.get('RPMX', 'rpmx'), 'sign', '--signing-key', str(args.signing_key), str(rpm)], check=True)
    build_state = publication_state(state)
    seed_history = {name: pins for name, pins in state['published'].get('rhel_seeds', {}).items()
                    if name not in state['builds']}
    seed_history.update(seeds)
    if seed_history:
        build_state['rhel_seeds'] = seed_history
    build_state.update(commit=commit, candidate_commit=state['commit'], tree=tree)
    if args.signing_key:
        generation.publish(args.output, state['arches'], build_state, args.signing_key,
                           unchanged if incremental else None)
    artifacts.write_json(args.output / 'build-state.json', build_state)
