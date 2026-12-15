"""Run the native scenarios in isolated processes after preparing one baseline."""

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import io
import json
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

if __package__:
    from .test_build_waves_integration import BuildWavesIntegration as Native
else:
    from test_build_waves_integration import BuildWavesIntegration as Native


def scenario(name, root, arch, rpmx, tools):
    # Fixture imports replace sys.modules entries. Never share an interpreter
    # between concurrent scenarios, or a mutable rpmx repository cache.
    Native.root, Native.arch, Native.rpmx, Native.tools = root, arch, rpmx, tools
    Native.empty = root / 'empty'
    Native.baseline_project = root / 'baseline'
    Native.baseline = json.loads((Native.baseline_project / '.work/transaction/state.json').read_text())
    Native.published = root / 'published'
    log = io.StringIO()
    start = time.monotonic()
    with tempfile.TemporaryDirectory(dir=root, prefix='worker-') as cache:
        Native.cache = Path(cache) / 'cas'
        os.environ['RPMX_CACHE'] = str(Native.cache)
        result = unittest.TextTestRunner(stream=log, verbosity=2).run(Native(name))
    passed = result.wasSuccessful() and result.testsRun == 1 and not result.skipped
    return passed, time.monotonic() - start, log.getvalue()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--jobs', type=int, choices=range(1, 5), default=2)
    parser.add_argument('--prepare-only', action='store_true', help='seed the baseline without running scenarios')
    args = parser.parse_args(argv)
    if os.environ.get('RUN_RPM_INTEGRATION') != '1':
        parser.error('set RUN_RPM_INTEGRATION=1 to build real RPMs')
    names = unittest.defaultTestLoader.getTestCaseNames(Native)
    if not names:
        parser.error('no native scenarios discovered')
    # Start the longest multi-wave scenarios first.
    names.sort(key=lambda name: not name.startswith(('test_clean_abi_', 'test_four_waves_', 'test_generic_consumer_')))
    start = time.monotonic()
    try:
        Native.setUpClass()
        print(f'Baseline ready in {time.monotonic() - start:.1f}s', flush=True)
        if args.prepare_only:
            return 0
        failures = []
        with ProcessPoolExecutor(args.jobs, mp_context=multiprocessing.get_context('spawn')) as pool:
            tasks = {pool.submit(scenario, name, Native.root, Native.arch, Native.rpmx, Native.tools): name
                     for name in names}
            for task in as_completed(tasks):
                passed, duration, details = task.result()
                print(f'{tasks[task]}: {duration:.1f}s', flush=True)
                if not passed:
                    failures.append(tasks[task])
                    print(details, file=sys.stderr)
        print(f'{len(tasks)} scenarios in {time.monotonic() - start:.1f}s, {len(failures)} failed')
        return int(bool(failures))
    finally:
        Native.doClassCleanups()


if __name__ == '__main__':
    sys.exit(main())
