"""Rehearse a confirmed update, interrupted uploads and pinned reads in private R2."""

import json
import os
from pathlib import Path
import shutil
import sys
from unittest.mock import patch

from eternal_build.adapters import github, repository
from eternal_build.services import publisher
from eternal_build.services.integration import git
from test_candidate_release import ARCHES, SHA, candidate_fixture
from test_publish import build_fixtures, command


def prepare():
    build_fixtures(Path.cwd() / 'rpmbuild')
    packages = Path('seed/packages')
    for arch in ARCHES:
        (packages / arch).mkdir(parents=True)
        for name in ('publish-kept', 'publish-fixture'):
            shutil.copy(f'rpmbuild/RPMS/noarch/{name}-1-1.noarch.rpm', packages / arch)
    (packages / 'src').mkdir()
    for name in ('publish-kept', 'publish-fixture'):
        shutil.copy(f'rpmbuild/SRPMS/{name}-1-1.src.rpm', packages / 'src')
    (packages / 'build-state.json').write_text(json.dumps({'commit': '1', 'tree': '1'}))
    command('scripts/publish-repo.sh', '--packages', packages, '--output', 'seed')
    baseline = {arch: repository.baseline_packages(Path('seed/rolling') / arch) for arch in ARCHES}
    candidate_fixture(Path('update'), Path('rpmbuild/RPMS/noarch/publish-fixture-2-1.noarch.rpm'),
                      Path('rpmbuild/SRPMS/publish-fixture-2-1.src.rpm'), baseline, git('rev-parse', 'HEAD^{tree}'))


def rehearse():
    from botocore.exceptions import ReadTimeoutError

    client, bucket = publisher.staging_client()
    prefix = f"publication-tests/{os.environ['GITHUB_RUN_ID']}/{os.environ['GITHUB_RUN_ATTEMPT']}"
    key = prefix + '/current.json'
    first = publisher.publish(client, bucket, prefix, Path('seed/rolling'), '1', '1', None, accepted='seed')
    pinned, _ = publisher.read_pointer(client, bucket, key)
    artifact = github.api("actions/artifacts/" + os.environ['CANDIDATE_ID'])
    item = dict(commit=git('rev-parse', 'HEAD'), tree=git('rev-parse', 'HEAD^{tree}'), parent='seed',
                source=SHA, digest=artifact['digest'], id=artifact['id'], run=int(os.environ['GITHUB_RUN_ID']),
                state=repository.digest(Path('update/candidate/state.json')))
    state = dict(commit=item['commit'], unpublished=[item])
    put = client.put_object
    interruptions = ['manifest.json', 'current.json']

    def interrupt(**request):
        response = put(**request)
        if interruptions and request['Key'].endswith('/' + interruptions[0]):
            lost = interruptions.pop(0)
            if lost == 'manifest.json' and publisher.read_pointer(client, bucket, key)[0] != pinned:
                raise ValueError('partial generation became visible')
            print('Simulating lost response for', lost)
            raise ReadTimeoutError(endpoint_url='staging')
        return response

    with patch.object(client, 'put_object', side_effect=interrupt):
        publisher.drain(client, bucket, prefix, state, 'https://unreachable.invalid')
    second, _ = publisher.read_pointer(client, bucket, key)
    if interruptions or second['parent'] != first or second['accepted'] != item['digest']:
        raise ValueError('interrupted publication did not recover')
    publisher.drain(client, bucket, prefix, state, 'https://unreachable.invalid')
    if publisher.read_pointer(client, bucket, key)[0] != second:
        raise ValueError('duplicate delivery advanced publication')
    try:
        publisher.publish(client, bucket, prefix, Path('seed/rolling'), '1', '1', None, accepted='seed')
    except ValueError as error:
        if str(error) != 'publication parent changed':
            raise
    else:
        raise ValueError('stale publisher replaced a newer generation')
    for version, pointer in [('1', pinned), ('2', second)]:
        root = Path('reader') / version
        publisher.restore(client, bucket, prefix, pointer, root)
        for arch in (*ARCHES, 'SRPMS'):
            records = publisher.inventory(root / 'rolling' / arch)
            if {(r[0], r[3]) for r in records} != {('publish-kept', '1'), ('publish-fixture', version)}:
                raise ValueError('mixed repository versions')
        print('Verified pinned generation', version)


if __name__ == '__main__':
    {'prepare': prepare, 'rehearse': rehearse}[sys.argv[1]]()
