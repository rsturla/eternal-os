"""Recheck a settled PR build against a fresh PR or merge group baseline."""

import json
from pathlib import Path
import shutil
import sys
import tempfile
import time

from eternal_build.adapters import github, repository, rpmx
from eternal_build.adapters.storage import load_state, readiness_lock
from eternal_build.domain.model import Published, Transaction
from eternal_build.evidence import generation
from eternal_build.domain.requests import Initialise
from eternal_build.planner.checkpoint import invalidate
from eternal_build.planner.inputs import CHECKPOINT_INPUTS, entries, git, owner, tests_only
from eternal_build.planner.readiness import resolve_targets
from eternal_build.services.lock_refresh import StaleCheckpoint, dependency_interfaces, verify_refresh


def covers(root: Path, commit: str, base: str) -> bool:
    git(root, 'merge-base', '--is-ancestor', commit, base)
    paths = entries(git(root, 'diff', '--no-renames', '--name-only', '-z',
                        commit, base, '--', 'packages', '.rpmx-revision'))
    return not any(path == '.rpmx-revision' or (name := owner(path)) and
                   (path != f'packages/{name}/package.yaml' or not tests_only(root, commit, base, name))
                   for path in paths)


def queue_baseline(root: Path, url: str, base: str) -> Published:
    """Wait for the previous package merge, ignoring commits that publish no RPMs."""
    for attempt in range(31):
        manifest: Published = repository.read_remote(url.rstrip('/') + '/build-state.json', json.load)
        generation.authenticate(url, manifest)
        commit = manifest.get('commit')
        if not commit:
            raise ValueError('queue requires a published rolling generation')
        if covers(root, commit, base):
            return manifest
        if attempt < 30:
            print(f'Waiting for rolling publication of {base} (currently {commit})', file=sys.stderr, flush=True)
            time.sleep(30)
    raise ValueError('rolling publication is behind the merge group base')


def compatible(old: Transaction, current: Transaction) -> bool:
    """The selection must still describe this PR, including any repairs."""
    return bool(old['builds'] and not old['pending'] and not old.get('invalidated')
                and old['arches'] == current['arches']
                and set(old['requested']) == set(current['requested'])
                and set(current['requested']) <= old['builds'].keys()
                and old['policy'] == current['policy']
                and old['requirements'] == current['requirements']
                and all(old['catalog'][name] == current['catalog'].get(name)
                        for name in old['builds']))


def build_views(state: Transaction, args: Initialise, tool: str) -> dict[str, str]:
    """Replay each distinct pre-build candidate set on top of the new baseline."""
    snapshots: dict[tuple[str, ...], str] = {}
    views = {}
    for name, build in state['builds'].items():
        providers = tuple(sorted(p for p, key in build['view'].items()
                                 if p in state['builds'] and state['builds'][p]['wave'] < build['wave']
                                 and state['interfaces'][p] == key))
        if providers not in snapshots:
            view = state.copy()
            view['builds'] = {p: state['builds'][p] for p in providers}
            view['interfaces'] = {p: state['interfaces'][p] for p in providers}
            path = repository.frozen_view(view, args.state, args.artifacts, args.cache, tool=tool)
            snapshots[providers] = path.resolve().as_uri()
        views[name] = snapshots[providers]
    return views


def refresh(root: Path, current: Transaction, args: Initialise, previous: Path) -> bool:
    """Import a closure atomically. Never carry forward its published history."""
    old = load_state(previous)
    if git(root, 'rev-parse', old['commit'] + '^{tree}').decode().strip() != old['tree']:
        raise ValueError('checkpoint source tree differs from PR head')
    if not compatible(old, current):
        print('Checkpoint selection, policy or recipe plan changed', file=sys.stderr)
        return False
    changed = git(root, 'diff', '--name-only', old['tree'], current['tree'], '--', *CHECKPOINT_INPUTS)
    if changed:
        print('Checkpoint inputs changed:', changed.decode().strip(), file=sys.stderr)
        return False
    artifacts = args.artifacts
    locks = []
    invalidated: set[str] = set()
    for name, build in old['builds'].items():
        for arch, target in build['targets'].items():
            if not args.queue_base:
                path = readiness_lock(build['wave'], name, arch)
                if not (previous.parent / path).is_file():
                    print(f'Missing checkpoint lock for {name}/{arch}', file=sys.stderr)
                    return False
                if previous.parent != args.state.parent:
                    locks.append((name, path))
            record = repository.checked_binaries(
                repository.binary_directory(artifacts, name, arch, build['wave']), name, arch)
            if (record['binaries'] != {r['file']: r['sha256'] for r in target['rpms']}
                    or record.get('view') != build['view']
                    or record.get('consumed') != target['consumed']
                    or record.get('locked') != target.get('locked')):
                raise ValueError(f'checkpoint evidence differs for {name}/{arch}')

    # Keep wave numbers for source artifact lookup. New work starts after
    # these builds and receives a fresh budget and monotonically newer release.
    trial = current.copy()
    trial['builds'] = old['builds']
    trial['interfaces'] = old['interfaces']
    trial['wave'] = trial['wave_start'] = old['wave']
    trial['build_release'] = max(current['build_release'], old['build_release'] + 1)
    trial['surfaces'] = {**old.get('surfaces', {}), **current.get('surfaces', {})}
    if current['published'] == old['published'] and current['baseline'] == old['baseline']:
        trial['baseline_interfaces'] = old['baseline_interfaces']
    else:
        # Older releases lack a signed index. Derive their interfaces from
        # checksum-verified baseline RPMs, just as advance() does for new builds.
        trial['baseline_interfaces'] = {name: dict(values)
                                        for name, values in current['baseline_interfaces'].items()}
        with tempfile.TemporaryDirectory(prefix='eternal-baseline-') as directory:
            for name in old['builds']:
                baseline = trial['baseline_interfaces'].setdefault(name, {})
                for arch in trial['arches']:
                    if arch not in baseline:
                        baseline[arch] = repository.baseline_interface(trial, name, arch, Path(directory))
        tool = rpmx.executable()
        snapshots = build_views(trial, args, tool)
        before, after = dependency_interfaces(old), dependency_interfaces(trial)
        with tempfile.TemporaryDirectory(prefix='eternal-refresh-') as scratch:
            def probe(name: str, arch: str):
                wave = old['builds'][name]['wave']
                lock = previous.parent / readiness_lock(wave, name, arch)
                if not lock.is_file():
                    return {'reason': 'missing previous input lock'}
                output = Path(scratch) / name / arch
                failure = rpmx.resolve(tool, root / 'packages' / name / 'package.yaml',
                                       arch, snapshots[name], args.cache, output, old['build_release'] + wave)
                if failure is not None:
                    return failure
                planned = json.loads(lock.read_text())
                resolved = json.loads((output / 'inputs' / lock.name).read_text())
                try:
                    verify_refresh(old, trial, name, arch, planned, resolved, before, after)
                except StaleCheckpoint as error:
                    return {'reason': str(error)}
                return None

            results = resolve_targets(sorted(old['builds']), current['arches'], probe)
            for (name, arch), result in sorted(results.items()):
                if result is not None:
                    print(f'Checkpoint inputs changed for {name}/{arch}: {result}', file=sys.stderr)
                    if args.queue_base or not github.preparing():
                        return False
                    invalidated.add(name)
            if invalidated:
                invalidate(trial, invalidated)
                if not trial['builds']:
                    return False
    # A refreshed PR may face another base change at queue admission.
    # Preserve the original readiness locks for that next comparison.
    for name, path in locks:
        if name not in trial['builds']:
            continue
        destination = args.state.parent / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(previous.parent / path, destination)
    trial['reused_from'] = {'commit': old['commit'], 'tree': old['tree'], 'packages': sorted(trial['builds'])}
    current.update(trial)
    return True
