"""Worker arguments and defaults participate in the RPM production input hash."""

import json
import os
from pathlib import Path

from eternal_build.domain.requests import Accept, Acceptance, NativeBatch, Prepare, Rebuild, Verify, VerifyNative
from eternal_build.services import artifacts, native_batch, native_verify


def worker_commands(parser):
    subparsers = parser.add_subparsers(dest='operation', required=True)
    batch = subparsers.add_parser('native-batch')
    batch.set_defaults(function=native_batch.run, request=NativeBatch)
    batch.add_argument('--cache', type=Path, required=True)
    batch.add_argument('--payload-store', type=Path, help='use staged lock objects instead of per-recipe archives')
    verify = subparsers.add_parser('verify-native')
    verify.set_defaults(function=native_verify.run, request=VerifyNative)
    verify.add_argument('--package', required=True)
    for command in (batch, verify):
        for path in ('batch', 'assignment', 'state', 'inputs', 'output'):
            command.add_argument('--' + path, type=Path, required=True)
        command.add_argument('--expected', required=True, help='batch SHA-256 from the trusted dispatcher')
        command.add_argument('--rpmx', default=os.environ.get('RPMX', 'rpmx'))
    for name, function, request in (
            ('prepare', artifacts.prepare, Prepare),
            ('rebuild', artifacts.rebuild, Rebuild),
            ('accept', artifacts.accept, Accept),
            ('accept-batch', artifacts.accept_batch, Acceptance),
            ('verify', artifacts.verify, Verify)):
        command = subparsers.add_parser(name)
        command.set_defaults(function=function, request=request)
        command.add_argument('--output', type=Path, required=True)
        if name == 'prepare':
            command.add_argument('--package', required=True)
            command.add_argument('--build-release')
            command.add_argument('--repository-snapshot')
            command.add_argument('--transaction', type=Path)
            command.add_argument('--candidates', type=Path)
        elif name != 'accept-batch':
            command.add_argument('--bundle', type=Path, required=True)
        if name == 'rebuild':
            command.add_argument('--arch', choices=['x86_64', 'aarch64'], required=True)
            command.add_argument('--inputs', type=Path, required=True)
            command.add_argument('--transaction', type=Path)
        if name == 'accept':
            command.add_argument('--arch', choices=['x86_64', 'aarch64'], required=True)
            command.add_argument('--binaries', type=Path, required=True)
            command.add_argument('--repository', type=Path, required=True)
        if name == 'accept-batch':
            command.add_argument('--state', type=Path, required=True)
            command.add_argument('--artifacts', type=Path, required=True)
            command.add_argument('--packages', type=json.loads, required=True, help='JSON array of source package names')
            command.add_argument('--arch', choices=['x86_64', 'aarch64'], required=True)
            command.add_argument('--repository', type=Path, required=True)
        if name in ('prepare', 'rebuild'):
            command.add_argument('--cache', type=Path, default=Path.home() / '.cache/rpmx/cas')
            command.add_argument('--rpmx', default=os.environ.get('RPMX', 'rpmx'))
            command.add_argument('--signing-key', type=Path)
