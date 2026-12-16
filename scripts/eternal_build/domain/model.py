"""Transaction JSON and scheduling views. Keep RPM production rules outside this module.

The CLI keeps the original dictionaries, including transport metadata such as
commit and tree IDs. These types neither validate nor rewrite persisted state.
"""

from dataclasses import dataclass
from typing import NotRequired, TypedDict

from .elf import Object


class Output(TypedDict):
    name: str
    provides: list[str]


class Provider(Output):
    exclusions: NotRequired[list[str]]
    source: str
    requires: list[str]


class Surface(TypedDict):
    objects: NotRequired[dict[str, Object]]
    layout: NotRequired[str]
    arch: str
    provides: list[str]
    contract: str
    clauses: NotRequired[list[list[str]]]
    abi: str
    incorporated: str
    tools: str
    full: str


class Candidate(Provider):
    objects: NotRequired[dict[str, Object]]
    exports: NotRequired[dict[str, str]]
    arch: str
    evr: list[str]
    contract: list[list[str]]
    payload: list[list[str]]
    file: str
    sha256: str
    sha512: str


class Repository(TypedDict):
    """The candidate filter retained from a profile by catalog()."""

    exclude: list[str]


class Target(TypedDict):
    has_tests: NotRequired[bool]
    test_packages: NotRequired[list[str]]
    sources: list[str]
    outputs: list[Output]
    provides: list[str]
    requires: list[str]
    build_requires: list[str]
    candidate_repository: Repository | None


class Package(TypedDict):
    rhel_seed: NotRequired[dict[str, str]]
    hash: str
    targets: dict[str, Target]


# Both maps are keyed by source package, then architecture. A missing interface
# in a build's view means that the build used the published provider.
Interfaces = dict[str, dict[str, str]]
Consumed = dict[str, dict[str, list[str]]]


# Source provider -> binary names present in a verified input lock.
Locked = dict[str, list[str]]
LockHistory = dict[str, dict[str, Locked]]


class Published(TypedDict):
    rhel_seeds: NotRequired[dict[str, dict[str, str]]]
    evidence: NotRequired[dict[str, str]]
    hashes: dict[str, str]
    schema: NotRequired[int]
    commit: NotRequired[str]
    build_release: NotRequired[int]
    consumed: NotRequired[Consumed]
    locked: NotRequired[LockHistory]


class BuildTarget(TypedDict):
    rpms: list[Candidate]
    requires: list[str]
    provides: list[str]
    consumed: list[str]
    locked: NotRequired[Locked]
    fingerprint: str


class Build(TypedDict):
    built_recipe: NotRequired[str]
    wave: int
    view: Interfaces
    candidate_inputs: list[str]
    targets: dict[str, BuildTarget]


class Blocked(TypedDict):
    providers: list[str]
    targets: dict[str, dict[str, object]]


class ReusedFrom(TypedDict):
    commit: str
    tree: str
    packages: list[str]


class RepairWave(TypedDict):
    wave: int
    packages: dict[str, dict]


class Transaction(TypedDict):
    schema: int
    commit: str
    tree: str
    requirements: list[dict[str, object]]
    snapshot: NotRequired[str]
    repositories: NotRequired[dict[str, str]]
    reused_from: NotRequired[ReusedFrom]
    arches: list[str]
    catalog: dict[str, Package]
    baseline: dict[str, list[Provider]]
    published: Published
    recovered: NotRequired[Published]
    policy: dict[str, list[str]]
    builds: dict[str, Build]
    baseline_interfaces: Interfaces
    surfaces: NotRequired[dict[str, dict[str, Surface]]]
    interfaces: Interfaces
    requested: list[str]
    invalidated: NotRequired[list[str]]
    repairs: list[str]
    pending: list[str]
    blocked: NotRequired[dict[str, Blocked]]
    reasons: dict[str, list[str]]
    build_release: int
    wave: int
    wave_start: NotRequired[int]
    closure_history: NotRequired[dict[str, RepairWave]]


def replaced_sources(state: Transaction) -> set[str]:
    """Publication replaces a source across every architecture in the generation."""
    return {rpm['source'] for build in state['builds'].values()
            for target in build['targets'].values() for rpm in target['rpms']}


@dataclass(frozen=True)
class InputView:
    """One provider as seen by a consumer and by the current repository."""

    consumed: str | None
    current: str | None

    @property
    def changed(self) -> bool:
        return self.current is not None and self.consumed != self.current


def input_view(state: Transaction, consumer: str, provider: str, arch: str) -> InputView:
    baseline = state['baseline_interfaces'].get(provider, {}).get(arch)
    current = state['interfaces'].get(provider, {}).get(arch)
    build = state['builds'].get(consumer)
    consumed = build['view'].get(provider, {}).get(arch, baseline) if build else baseline
    return InputView(consumed, current)
