"""Plan, run, inspect and publish Eternal RPM transactions."""

import argparse
import json
import os
from pathlib import Path
import subprocess

from eternal_build.adapters import github
from eternal_build.adapters.events import operation
from eternal_build.domain.requests import Advance, Collect, Execute, Export, Initialise, Release, Report, Resume
from eternal_build.planner import graph, retirements
from eternal_build.planner.report import report
from eternal_build.planner.handoff import handoff
from eternal_build.services import acceptance_audit, base_image, execution, publication, transaction
from eternal_build.worker_cli import worker_commands


def transaction_commands(operations):
    retirement = operations.add_parser('retirement-plan', help='preview withdrawals without modifying the repository')
    retirement.add_argument('--state', type=Path, required=True)
    retirement.add_argument('--intent', type=Path)
    retirement.add_argument('--root', action='append', help='image package to trace (default: eternal-base)')
    retirement.set_defaults(function=retirements.report)
    export = operations.add_parser('handoff', help='export a frozen wave for the staging coordinator')
    export.add_argument('--state', type=Path, required=True)
    export.add_argument('--revision', required=True, help='trusted transaction revision digest')
    export.set_defaults(function=handoff)
    for name in ('plan', 'dry-run', 'explain'):
        command = operations.add_parser(name, help='inspect a saved decision without dispatching builds')
        command.add_argument('--state', type=Path, required=True)
        if name == 'explain':
            command.add_argument('package')
        command.set_defaults(function=report, request=Report)
    for name, function, request in (
            ('init', transaction.initialise, Initialise),
            ('resume', transaction.reuse, Resume),
            ('advance', transaction.advance, Advance),
            ('view', transaction.view, Export),
            ('seal', transaction.seal, Export)):
        command = operations.add_parser(name, aliases=['reuse'] if name == 'resume' else [])
        command.add_argument('--state', type=Path, required=True)
        if name in ('init', 'resume', 'advance'):
            command.add_argument('--cache', type=Path, default=Path(os.environ.get('RPMX_CACHE', Path.home() / '.cache/rpmx/cas')))
        command.set_defaults(function=function, request=request)
        if name == 'init':
            command.add_argument('--checkpoint', type=Path)
            command.add_argument('--queue-base', help='Require publication of all package changes through this commit')
            command.add_argument('--artifacts', type=Path, default=Path('.work/candidates'))
            command.add_argument('--published-base', help='PR base containing the rolling generation')
            command.add_argument('--arch', choices=['all', *graph.ARCHES], default='all')
            command.add_argument('--packages', default='changed', help='changed or a JSON array')
            command.add_argument('--base-url', default='https://packages.eternal.sturla.tech')
            command.add_argument('--published', help='Read published recipe hashes from this URL')
            command.add_argument('--commit', default=None)
            command.add_argument('--build-release', type=int, required=True)
        elif name == 'resume':
            command.add_argument('--previous', type=Path, required=True)
            command.add_argument('--artifacts', type=Path, required=True)
            command.add_argument('--commit', default=None)
            command.add_argument('--build-release', type=int, required=True)
        else:
            command.add_argument('--artifacts', type=Path, required=True)
            if name == 'advance':
                command.add_argument('--final', action='store_true')
            else:
                command.add_argument('--output', type=Path, required=True)


def publication_commands(parser):
    commands = parser.add_subparsers(dest='operation', required=True)
    retest = commands.add_parser('retest', help='stage an installed-test edit against unchanged native RPMs')
    retest.add_argument('--candidate', type=Path, required=True)
    retest.add_argument('--tree', required=True)
    retest.add_argument('--repository', type=Path, required=True)
    retest.add_argument('--package', required=True)
    retest.add_argument('--output', type=Path, required=True)
    retest.set_defaults(function=acceptance_audit.retest)
    audit = commands.add_parser('compare-tests', help='compare installed test inputs after full acceptance')
    for side in ('before', 'after'):
        audit.add_argument('--' + side, type=Path, required=True)
        audit.add_argument('--' + side + '-tree', required=True)
    audit.set_defaults(function=acceptance_audit.report)
    base = commands.add_parser('check-base', help='verify a signed native eternal-base install offline')
    base.add_argument('--repository', type=Path, required=True)
    base.add_argument('--public-key', type=Path, required=True)
    base.add_argument('--index-sha256', required=True)
    base.add_argument('--output', type=Path, required=True)
    base.set_defaults(function=base_image.check)
    collect_parser = commands.add_parser('collect')
    collect_parser.add_argument('--states', type=Path, required=True)
    collect_parser.set_defaults(function=publication.collect, request=Collect)
    stage_parser = commands.add_parser('stage')
    stage_parser.add_argument('--state', type=Path, required=True)
    stage_parser.add_argument('--artifacts', type=Path, required=True)
    stage_parser.set_defaults(function=publication.stage, request=Export)
    pack_parser = commands.add_parser('pack')
    pack_parser.add_argument('--state', type=Path, required=True)
    pack_parser.add_argument('--artifacts', type=Path, required=True)
    pack_parser.set_defaults(function=publication.pack, request=Export)
    pool_parser = commands.add_parser('pool')
    pool_parser.add_argument('--state', type=Path, required=True)
    pool_parser.add_argument('--artifacts', type=Path, required=True)
    pool_parser.set_defaults(function=publication.pool, request=Export)
    release_parser = commands.add_parser('release')
    release_options(release_parser)
    for command in (collect_parser, stage_parser, pack_parser, pool_parser):
        command.add_argument('--output', type=Path, required=True)


def release_options(release_parser):
    release_parser.add_argument('--output', type=Path, required=True)
    release_parser.add_argument('--candidate', type=Path, required=True)
    release_parser.add_argument('--source-sha', required=True)
    release_parser.add_argument('--base-url', required=True)
    release_parser.add_argument('--signing-key', type=Path)
    release_parser.add_argument('--incremental', action='store_true',
                                help='stage changed RPMs and prior metadata for the existing bucket')
    release_parser.set_defaults(function=publication.prepare_release, request=Release)


def github_commands(parser):
    commands = parser.add_subparsers(dest='operation', required=True)
    for name, function in [('restore', github.restore), ('init', github.initialise), ('describe', github.describe), ('sources', github.sources),
                           ('record', github.record), ('dispatch', github.dispatch)]:
        command = commands.add_parser(name)
        command.add_argument('--transaction', type=Path, default=Path('.work/transaction'))
        command.set_defaults(function=function)
        if name == 'init':
            command.add_argument('--ref', required=True)
            command.add_argument('--pr-number', type=int)
            command.add_argument('--previous-context', type=Path)
        if name == 'restore':
            command.add_argument('--run', type=int)
            command.add_argument('--previous-sha')
            command.add_argument('--queue', action='store_true')
            command.add_argument('--published')
            command.add_argument('--ref', required=True)
            command.add_argument('--pr-number', type=int)
            command.add_argument('--base', help='Allow a settled candidate with the exact merged base tree')
            command.add_argument('--output', type=Path, default=Path('.work/previous'))
            command.add_argument('--artifacts', type=Path, default=Path('.work/candidates'))
        if name == 'sources':
            command.add_argument('--artifacts', type=Path, default=Path('.work/candidates'))
    command = commands.add_parser('acceptance', help='restore a sealed native batch')
    command.add_argument('--directory', type=Path, required=True)
    command.add_argument('--arch', choices=graph.ARCHES, required=True)
    command.add_argument('--packages', type=json.loads, required=True)
    command.set_defaults(function=github.acceptance)
    command = commands.add_parser('preflight')
    command.add_argument('--base', required=True)
    command.add_argument('--published', required=True)
    command.add_argument('--queue', action='store_true')
    command.set_defaults(function=github.preflight)
    command = commands.add_parser('source-cache')
    command.add_argument('--recipe', type=Path, required=True)
    command.set_defaults(function=github.source_cache)
    command = commands.add_parser('candidate')
    command.add_argument('--commit', required=True)
    command.add_argument('--run', type=int)
    command.add_argument('--pr-number', type=int)
    command.add_argument('--include-queue', action='store_true')
    command.set_defaults(function=github.candidate)
    command = commands.add_parser('freshness')
    command.add_argument('--commit', required=True)
    command.add_argument('--base', required=True)
    command.add_argument('--pr-number', type=int)
    command.set_defaults(function=github.freshness, run=None)
    command = commands.add_parser('import-pr')
    command.add_argument('--number', type=int, required=True)
    command.add_argument('--sha', required=True, help='Exact fork head SHA that a maintainer reviewed')
    command.set_defaults(function=github.import_pr)
    command = commands.add_parser('status')
    command.add_argument('--sha', required=True)
    command.add_argument('--result', choices=['success', 'failure'], required=True)
    command.set_defaults(function=lambda args: github.status(args.sha, args.result,
                         'RPM closure and acceptance passed' if args.result == 'success' else 'RPM transaction failed'))


def verify(args):
    tree = transaction.capture('git', '-C', transaction.ROOT, 'rev-parse', 'HEAD^{tree}').strip()
    state = publication.verify_candidate(args.candidate, tree, args.source_sha)
    print(json.dumps({'commit': state['commit'], 'tree': tree, 'verified': sorted(state['builds'])}))


def bootstrap(args):
    from eternal_build.services.bootstrap import run_bootstrap
    run_bootstrap(plan_only=args.plan_only)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest='command', required=True)
    transaction_commands(commands)
    execute = commands.add_parser('execute', help='build, seal, accept and export a local transaction')
    execute.add_argument('--state', type=Path, required=True)
    execute.add_argument('--artifacts', type=Path, required=True)
    execute.add_argument('--output', type=Path, required=True)
    execute.add_argument('--cache', type=Path, default=Path.home() / '.cache/rpmx/cas')
    execute.add_argument('--rpmx', default=os.environ.get('RPMX', 'rpmx'))
    execute.add_argument('--max-waves', type=int, default=32)
    execute.set_defaults(function=execution.build, request=Execute)
    clean = commands.add_parser('bootstrap', help='build downstream from the local ladder without publication')
    clean.add_argument('--plan-only', action='store_true', help='resolve the first wave without building it')
    clean.set_defaults(function=bootstrap)
    check = commands.add_parser('verify', help='verify an accepted candidate against the checkout')
    check.add_argument('--candidate', type=Path, required=True)
    check.add_argument('--source-sha')
    check.set_defaults(function=verify)
    release_options(commands.add_parser('publish', help='prepare a release directory for the bucket publisher'))
    worker_commands(commands.add_parser('worker', help='prepare, rebuild and accept packages'))
    publication_commands(commands.add_parser('candidate', help='manage transaction artifacts'))
    github_commands(commands.add_parser('github', help='transport transaction snapshots through Actions'))
    return root


def dispatch(args: argparse.Namespace) -> None:
    values = vars(args).copy()
    function = values.pop('function')
    command = values.pop('command')
    values.pop('operation', None)
    if command in ('init', 'resume', 'reuse') and args.commit is None:
        values['commit'] = transaction.capture('git', '-C', transaction.ROOT, 'rev-parse', 'HEAD').strip()
    request = values.pop('request', None)
    function(request(**values) if request is not None else args)


def main(argv: list[str] | None = None) -> None:
    cli = parser()
    args = cli.parse_args(argv)
    try:
        name = '.'.join(filter(None, (args.command, getattr(args, 'operation', None))))
        with operation(name):
            dispatch(args)
    except subprocess.CalledProcessError as error:
        cli.exit(1, f'{cli.prog} {args.command}: subprocess exited with status {error.returncode}\n')
    except (ValueError, RuntimeError, OSError) as error:
        cli.exit(1, f'{cli.prog} {args.command}: {error}\n')
