"""Synchronous execution using the same worker operations as hosted builds."""

from dataclasses import dataclass
from pathlib import Path
import shutil

from eternal_build.adapters.repository import load_state
from eternal_build.domain.requests import Acceptance, Prepare, Rebuild
from eternal_build.services import acceptance, artifacts


@dataclass(frozen=True)
class LocalExecutor:
    artifacts: Path
    cache: Path
    rpmx: str
    previous_candidate: Path | None = None

    def build_wave(self, state_path: Path) -> None:
        state = load_state(state_path)
        for package in state['pending']:
            suffix = f'w{state["wave"]}-{package}'
            prepared = self.artifacts / f'prepared-{suffix}'
            artifacts.prepare(Prepare(package=package, output=prepared, transaction=state_path,
                                      candidates=self.artifacts, cache=self.cache, rpmx=self.rpmx))
            bundle = self.artifacts / f'source-{suffix}'
            shutil.move(prepared / 'bundle', bundle)
            for arch in state['arches']:
                artifacts.rebuild(Rebuild(bundle=bundle, inputs=prepared / 'inputs', arch=arch,
                                          output=self.artifacts / f'binary-{suffix}-{arch}',
                                          transaction=state_path, cache=self.cache, rpmx=self.rpmx))

    def accept(self, state_path: Path, repository: Path) -> None:
        state = load_state(state_path)
        reused = acceptance.reuse(state, self.artifacts, self.previous_candidate) if self.previous_candidate else {}
        for arch in state['arches']:
            pending = sorted(state['builds'].keys() - set(reused.get(arch, [])))
            if not pending:
                continue
            artifacts.accept_batch(Acceptance(rpmx=self.rpmx, state=state_path, artifacts=self.artifacts,
                                               packages=pending, arch=arch,
                                               repository=repository, output=self.artifacts))
