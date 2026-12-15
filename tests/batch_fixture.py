"""Run real native jobs against a single frozen wave and record transfer costs."""

import hashlib
import json
import shutil
import time


class NativeReplay:
    def __init__(self, project, worker, command, arch, cache, rpmx):
        self.project = project
        self.worker = worker
        self.command = command
        self.arch = arch
        self.rpmx = rpmx
        self.work = project / '.work'
        self.inputs = self.work / 'batch-inputs'
        self.checkpoint = self.work / 'transaction/state.json'
        self.pool = self.work / 'artifacts'
        self.wave = json.loads(self.checkpoint.read_bytes())['wave']
        self.sources = {}
        self.keys = {}
        self.archives = 0
        self.attempts = []
        self.payloads = self.work / 'locked-payloads'
        self.cache = cache

    def prepare(self, names):
        start = time.monotonic()
        for name in names:
            path = self.inputs / name
            self.command(self.project, 'scripts/eternal-build', 'worker', 'prepare', '--package', name,
                         '--output', path, '--transaction', self.checkpoint, '--candidates', self.pool,
                         '--cache', self.cache, '--rpmx', self.rpmx)
            manifest = path / 'bundle/manifest.json'
            target = json.loads(manifest.read_bytes())['targets'][self.arch]
            self.sources[name] = self.worker.artifacts.digest(manifest)
            self.keys[name] = self.worker.native_inputs.locked(path / f'bundle/inputs/{self.arch}.json',
                                                               target['inputs'])
            self.archives += (path / 'inputs' / target['file']).stat().st_size
            shutil.rmtree(path / 'inputs')
        self.worker.native_inputs.pack(self.payloads, self.cache, set.union(*self.keys.values()))
        self.prepare_seconds = time.monotonic() - start

    def run(self, names, *, interrupt_after=None):
        start = time.monotonic()
        work = self.work / f'attempt-{len(self.attempts)}'
        work.mkdir()
        checkpoint = self.inputs / names[0] / 'bundle/transaction.json'
        revision = 'a' * 64
        plan = hashlib.sha256(self.worker.encode(checkpoint, revision)).hexdigest()
        now = int(time.time())
        assignment = self.worker.identity.assign(revision, plan, now + 1800, now=now)
        wire = work / 'assignment.json'
        wire.write_bytes(self.worker.identity.canonical(assignment))
        batch = work / 'batch.json'
        items = [{'name': name, 'source': self.sources[name]} for name in names]
        batch.write_text(json.dumps({'schema': 'native-batch/v1', 'assignment': self.worker.identity.digest(assignment),
                                     'arch': self.arch, 'items': items}))
        output = work / 'out'
        common = ['--batch', batch, '--expected', self.worker.artifacts.digest(batch), '--assignment', wire,
                  '--inputs', self.inputs, '--state', checkpoint, '--output', output, '--rpmx', self.rpmx]
        # Simulate a lost source download after earlier targets have committed.
        if interrupt_after is not None:
            missing = self.inputs / names[interrupt_after] / 'bundle/manifest.json'
            missing.rename(work / 'missing')
        try:
            result = self.command(self.project, 'scripts/eternal-build', 'worker', 'native-batch', *common,
                                  '--payload-store', self.payloads, '--cache', work / 'cache',
                                  success=interrupt_after is None)
        finally:
            if interrupt_after is not None:
                (work / 'missing').rename(missing)
        completed = sorted(path.name for path in output.iterdir())
        if completed != sorted(names[:interrupt_after]) or bool(result.returncode) != (interrupt_after is not None):
            raise AssertionError(f'unexpected native batch completion: {completed}')
        for name in completed:
            self.command(self.project, 'scripts/eternal-build', 'worker', 'verify-native', '--package', name, *common)
        self.attempts.append({'assigned': names, 'verified': completed, 'seconds': time.monotonic() - start,
                              'restored_bytes': sum(p.stat().st_size for p in (work / 'cache').glob('sha*/*') if p.is_file())})
        return output

    def report(self):
        metrics = {'arch': self.arch, 'source_seconds': self.prepare_seconds, 'attempts': self.attempts,
                   'archive_bytes': self.archives,
                   'unique_bytes': sum(path.stat().st_size for path in self.payloads.glob('shadow/v1/sha256/*'))}
        (self.work / 'batch-report.json').write_text(json.dumps(metrics, sort_keys=True, indent=2))


class RecoveryExecutor:
    def __init__(self, replay, executor):
        self.replay = replay
        self.executor = executor

    def build_wave(self, state):
        replay = self.replay
        names = json.loads(state.read_bytes())['pending']
        replay.pool.mkdir(parents=True, exist_ok=True)
        replay.prepare(names)
        first = replay.run(names, interrupt_after=len(names) // 2)
        verified = replay.attempts[0]['verified']
        retry = replay.run([name for name in names if name not in verified])
        replay.report()
        for name in names:
            suffix = f'w{replay.wave}-{name}'
            shutil.move(replay.inputs / name / 'bundle', replay.pool / f'source-{suffix}')
            destination = replay.pool / f'binary-{suffix}-{replay.arch}'
            destination.mkdir()
            source = first if name in verified else retry
            shutil.move(source / name, destination / name)

    def accept(self, state, repository):
        self.executor.accept(state, repository)
