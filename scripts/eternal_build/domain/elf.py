"""Recorded dynamic object metadata."""

from typing import TypedDict


class Object(TypedDict):
    target: list[str]
    soname: str
    needed: list[str]
    exports: dict[str, str]
    imports: list[str]
    dynamic: bool
    executable: bool
    required: dict[str, str]
    weak: list[str]
