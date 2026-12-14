"""Cross-check the one-time receipt migration against the archived #99 transaction."""

import hashlib
import json
from pathlib import Path
import sys
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'scripts'))
from eternal_build.evidence.recovery import audited
from eternal_build.services.artifacts import input_history


def audit(state, archive):
    previous = state['published']
    assert audited(previous)
    old = json.loads(archive.read('state.json'))
    assert old['commit'] == previous['candidate_commit'] and old['tree'] == previous['tree']
    assert old['build_release'] + old['wave'] == previous['build_release']
    assert not old['pending'] and len(old['builds']) == 119
    assert previous['hashes'] == {name: r['hash'] for name, r in old['catalog'].items()}
    count = 0
    for arch in ('x86_64', 'aarch64'):
        inventory = {r['name']: r['checksum'] for r in state['baseline'][arch]}
        assert len(inventory) == len(state['baseline'][arch]) == 455
        for name, build in old['builds'].items():
            target = build['targets'][arch]
            for rpm in target['rpms']:
                assert inventory.pop(rpm['name']) == 'sha256:' + rpm['sha256']
            path = f"readiness/wave-{build['wave']}/{name}/{arch}/inputs/{arch}.json"
            data = json.loads(archive.read(path))
            inputs = data['inputs']
            assert not inputs.get('tests') and not inputs.get('cross')
            for root in filter(None, [inputs['root'], inputs.get('sysroot')]):
                for packages in root['packages'].values():
                    assert all(p['origin']['repository'] == 'eternal' for p in packages)
            paths = {digest.replace(':', '/', 1) for digest in data['payloads']}
            expected = input_history(Path('.'), paths, inputs, dict(catalog=old['catalog'], builds={}), arch)
            assert expected['consumed'] == target['consumed']
            assert expected['consumed'] == state['recovered']['consumed'][name][arch]
            assert expected['locked'] == state['recovered']['locked'][name][arch]
            count += 1
        assert not inventory
    print(f'{count} recovered target locks match the archived inputs')


if __name__ == '__main__':
    if not __debug__:
        raise SystemExit('enable Python assertions to run the audit')
    with Path(sys.argv[2]).open('rb') as archive:
        digest = hashlib.file_digest(archive, 'sha256').hexdigest()
        if digest != '232a7e46775518889053513313410461b251433c848ee7f8bc55123f1d8718fb':
            raise SystemExit('unexpected #99 transaction archive checksum')
        archive.seek(0)
        with ZipFile(archive) as source:
            audit(json.loads(Path(sys.argv[1]).read_text()), source)
