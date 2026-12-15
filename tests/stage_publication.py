"""Exercise the real publisher on two disposable, self-contained R2 repositories."""

import json
import os
from pathlib import Path
import shutil
import sys
from unittest.mock import patch

from eternal_build.services.publisher import publish
from test_publish import build_fixtures, command


def prepare():
    build_fixtures(Path.cwd() / 'rpmbuild')
    for version in ('1', '2'):
        root = Path(version)
        packages = root / 'packages'
        for arch in ('x86_64', 'aarch64'):
            (packages / arch).mkdir(parents=True)
            for name in ('publish-kept-1', f'publish-fixture-{version}'):
                shutil.copy(f'rpmbuild/RPMS/noarch/{name}-1.noarch.rpm', packages / arch)
        (packages / 'src').mkdir()
        for name in ('publish-kept-1', f'publish-fixture-{version}'):
            shutil.copy(f'rpmbuild/SRPMS/{name}-1.src.rpm', packages / 'src')
        (packages / 'build-state.json').write_text(json.dumps({'commit': version, 'tree': version}))
        command('scripts/publish-repo.sh', '--packages', packages, '--output', root)


def rehearse():
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ReadTimeoutError

    client = boto3.client('s3', region_name='auto', endpoint_url=os.environ['AWS_ENDPOINT_URL'],
                          config=Config(retries={'mode': 'standard', 'total_max_attempts': 5}))
    bucket = os.environ['R2_STAGING_BUCKET']
    if bucket != 'eternal-build-staging':
        raise ValueError('expected the private staging bucket')
    prefix = f"publication-tests/{os.environ['GITHUB_RUN_ID']}/{os.environ['GITHUB_RUN_ATTEMPT']}"

    def promote(version, parent):
        return publish(client, bucket, prefix, Path(version) / 'rolling', version, version, parent)

    first = promote('1', None)
    put = client.put_object
    interruptions = ['manifest.json', 'current.json']

    def interrupt(**request):
        response = put(**request)
        if interruptions and request['Key'].endswith('/' + interruptions[0]):
            key = interruptions.pop(0)
            if key == 'manifest.json':
                pointer = client.get_object(Bucket=bucket, Key=f'{prefix}/current.json')
                if json.loads(pointer['Body'].read())['generation'] != first:
                    raise ValueError('partial generation became visible')
            print('Simulating lost response for', key)
            raise ReadTimeoutError(endpoint_url='staging')
        return response

    with patch.object(client, 'put_object', side_effect=interrupt):
        second = promote('2', first)
    if interruptions or second == first:
        raise ValueError('interrupted publication did not recover')
    try:
        promote('1', None)
    except ValueError as error:
        if str(error) != 'publication parent changed':
            raise
    else:
        raise ValueError('stale publisher replaced a newer generation')
    for generation in (first, second):
        key = f'{prefix}/generations/{generation}/rolling/build-state.json'
        print('Readable generation:', client.get_object(Bucket=bucket, Key=key)['Body'].read())


if __name__ == '__main__':
    {'prepare': prepare, 'rehearse': rehearse}[sys.argv[1]]()
