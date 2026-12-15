#!/usr/bin/env python3
"""Run independent rpmx checks concurrently and report in recipe order."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import os
import shutil
from pathlib import Path
import subprocess
import sys


def main(root, rpmx, *, base, strict):
    recipes = [path for directory in ('packages', 'bootstrap/recipes')
               for path in sorted((root / directory).glob('*/package.yaml'), key=os.fspath) if path.is_file()]
    if base:
        from eternal_build.planner.inputs import selected
        names = [path.parent.name for path in recipes if path.parent.parent == root / 'packages']
        changed = set(selected(names, base))
        recipes = [path for path in recipes if path.parent.parent == root / 'packages' and path.parent.name in changed]
    if not recipes:
        sys.exit('no recipes found under packages/ or bootstrap/recipes/')

    if not shutil.which(rpmx):
        sys.exit(f'cannot execute rpmx: {rpmx}')

    args = ['--strict'] if strict else []

    def lint(recipe):
        return subprocess.run([rpmx, 'lint', recipe, *args], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT)

    status = 0
    with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 1)) as pool:
        for recipe, result in zip(recipes, pool.map(lint, recipes)):
            sys.stdout.buffer.write(f'==> lint {recipe.relative_to(root)}\n'.encode())
            sys.stdout.buffer.write(result.stdout)
            sys.stdout.buffer.flush()
            if result.returncode and not status:
                status = result.returncode if result.returncode > 0 else 128 - result.returncode
    return status


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('rpmx')
    parser.add_argument('--base')
    parser.add_argument('--strict', action='store_true')
    sys.exit(main(Path(__file__).resolve().parents[1], **vars(parser.parse_args())))
