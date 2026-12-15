"""Inputs shared by local execution and individual hosted worker commands."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, kw_only=True)
class Execute:
    state: Path
    artifacts: Path
    output: Path
    rpmx: str
    cache: Path
    max_waves: int = 32


@dataclass(frozen=True, kw_only=True)
class Advance:
    rpmx: str | None = None
    state: Path
    artifacts: Path
    cache: Path
    final: bool = False


@dataclass(frozen=True, kw_only=True)
class Export:
    rpmx: str | None = None
    state: Path
    artifacts: Path
    output: Path


@dataclass(frozen=True, kw_only=True)
class Prepare:
    package: str
    output: Path
    cache: Path
    rpmx: str
    transaction: Path | None = None
    candidates: Path | None = None
    signing_key: Path | None = None
    build_release: str | None = None
    repository_snapshot: str | None = None


@dataclass(frozen=True, kw_only=True)
class Rebuild:
    arch: str
    bundle: Path
    inputs: Path | None
    cache: Path
    output: Path
    rpmx: str
    transaction: Path | None = None
    signing_key: Path | None = None


@dataclass(frozen=True, kw_only=True)
class Acceptance(Export):
    arch: str
    repository: Path
    packages: list[str]


@dataclass(frozen=True, kw_only=True)
class Verify:
    bundle: Path
    output: Path


@dataclass(frozen=True, kw_only=True)
class Accept(Verify):
    binaries: Path
    repository: Path
    arch: str
    rpmx: str | None = None


@dataclass(frozen=True, kw_only=True)
class Initialise:
    state: Path
    cache: Path
    commit: str
    build_release: int
    base_url: str
    published: str | None
    packages: str
    arch: str
    checkpoint: Path | None = None
    artifacts: Path = Path('.work/candidates')
    published_base: str | None = None
    queue_base: str | None = None


@dataclass(frozen=True, kw_only=True)
class Resume:
    state: Path
    cache: Path
    commit: str
    build_release: int
    previous: Path
    artifacts: Path


@dataclass(frozen=True, kw_only=True)
class Report:
    state: Path
    package: str | None = None


@dataclass(frozen=True, kw_only=True)
class Collect:
    states: Path
    output: Path


@dataclass(frozen=True, kw_only=True)
class Release:
    candidate: Path
    source_sha: str
    base_url: str
    output: Path
    signing_key: Path | None = None
    incremental: bool = False


@dataclass(frozen=True, kw_only=True)
class NativeRequest:
    batch: Path
    expected: str
    assignment: Path
    state: Path
    inputs: Path
    output: Path
    rpmx: str


@dataclass(frozen=True, kw_only=True)
class VerifyNative(NativeRequest):
    package: str


@dataclass(frozen=True, kw_only=True)
class NativeBatch(NativeRequest):
    cache: Path
    payload_store: Path | None = None
