"""Run independent rpmx checks concurrently and report in recipe order."""

from concurrent.futures import ThreadPoolExecutor
import os
import shutil
from pathlib import Path
import subprocess
import sys


def main(root, rpmx, *args):
    recipes = [path for directory in ('packages', 'bootstrap/recipes')
               for path in sorted((root / directory).glob('*/package.yaml')) if path.is_file()]
    if not recipes:
        sys.exit('no recipes found under packages/ or bootstrap/recipes/')

    if not shutil.which(rpmx):
        sys.exit(f'cannot execute rpmx: {rpmx}')

    def lint(recipe):
        return subprocess.run([rpmx, 'lint', recipe, *args], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT)

    failed = False
    with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 1)) as pool:
        for recipe, result in zip(recipes, pool.map(lint, recipes)):
            sys.stdout.buffer.write(f'==> lint {recipe.relative_to(root)}\n'.encode())
            sys.stdout.buffer.write(result.stdout)
            sys.stdout.buffer.flush()
            if result.returncode:
                failed = True
    return int(failed)


if __name__ == '__main__':
    sys.exit(main(Path(__file__).resolve().parents[1], *sys.argv[1:]))
