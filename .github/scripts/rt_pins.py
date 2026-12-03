# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Dependency pins for the release train (reusable_release_train.yml), ported unchanged from the
# train's bump step. Finding and rewriting dependency pins with minimal text edits: only the version
# tokens inside one requirement change, everything else in the file is left byte-for-byte.
#   python: a requirement string in pyproject.toml's [project] dependencies array
#   cargo:  a `crate = "x.y.z"` line in a Cargo.toml [dependencies] table (caret semantics)
from __future__ import annotations

import re
from dataclasses import dataclass

from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

__all__ = ["Pin", "PinError", "find_pin", "next_spec", "admits", "replace_spec"]

PYTHON: str = "python"
CARGO: str = "cargo"

_CLAUSE: re.Pattern[str] = re.compile(r"(===|==|~=|!=|<=|>=|<|>)(\s*)([^\s,;]+)")
_REQUIREMENT: re.Pattern[str] = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(\[[^\]]*\])?")
_CARGO_VERSION: re.Pattern[str] = re.compile(r"\d+(\.\d+){0,2}")


class PinError(ValueError):
    """A pin the bump step must not change on its own (unsupported shape, or a downgrade)."""


@dataclass(frozen=True)
class Pin:
    package: str
    kind: str
    spec: str  # the specifier as written, without surrounding whitespace
    start: int  # span of `spec` in the file text
    end: int


def _section(text: str, header: str) -> tuple[int, int] | None:
    """[start, end) of the body of a TOML table such as [project], up to the next table header."""
    match = re.search(r"^\[" + re.escape(header) + r"\][ \t]*\r?$", text, re.MULTILINE)
    if match is None:
        return None
    following = re.compile(r"^\[", re.MULTILINE).search(text, match.end())
    return match.end(), following.start() if following else len(text)


def _array_strings(text: str, start: int) -> list[tuple[int, int]]:
    """Spans of the string contents in the TOML array whose '[' is at `start` (comments skipped)."""
    spans: list[tuple[int, int]] = []
    i: int = start + 1
    while i < len(text):
        ch: str = text[i]
        if ch == "]":
            return spans
        if ch == "#":
            newline: int = text.find("\n", i)
            i = len(text) if newline < 0 else newline
        elif ch in "\"'":
            close: int = text.find(ch, i + 1)
            if close < 0:
                break
            spans.append((i + 1, close))
            i = close
        i += 1
    raise PinError("unterminated dependencies array")


def _find_python(text: str, package: str) -> Pin | None:
    section = _section(text, "project")
    if section is None:
        return None
    array = re.compile(r"^dependencies\s*=\s*\[", re.MULTILINE).search(text, *section)
    if array is None:
        return None
    for lo, hi in _array_strings(text, array.end() - 1):
        req = _REQUIREMENT.match(text, lo, hi)
        if req is None or canonicalize_name(req.group(1)) != canonicalize_name(package):
            continue
        marker: int = text.find(";", req.end(), hi)
        spec_hi: int = marker if marker >= 0 else hi
        spec: str = text[req.end():spec_hi]
        offset: int = len(spec) - len(spec.lstrip())
        return Pin(package, PYTHON, spec.strip(), req.end() + offset, req.end() + offset + len(spec.strip()))
    return None


def _find_cargo(text: str, crate: str) -> Pin | None:
    section = _section(text, "dependencies")
    if section is None:
        return None
    match = re.compile(r'^' + re.escape(crate) + r'[ \t]*=[ \t]*"([^"]*)"', re.MULTILINE).search(text, *section)
    if match is None:
        return None
    return Pin(crate, CARGO, match.group(1), match.start(1), match.end(1))


def find_pin(text: str, package: str, kind: str) -> Pin | None:
    return _find_python(text, package) if kind == PYTHON else _find_cargo(text, package)


def _series(v: Version) -> tuple[int, ...]:
    """The compatibility series: 0.x releases break on the minor, later ones on the major."""
    return (0, v.minor) if v.major == 0 else (v.major,)


def _next_series(v: Version) -> str:
    return f"0.{v.minor + 1}" if v.major == 0 else str(v.major + 1)


def _floor_text(version: str) -> str:
    """0.14.0 -> 0.14 (how the real pins write a series floor); 0.14.2 stays 0.14.2."""
    v = Version(version)
    if len(v.release) == 3 and v.micro == 0 and not (v.pre or v.post or v.dev or v.local):
        return f"{v.major}.{v.minor}"
    return version


def _caret_admits(spec: str, v: Version) -> bool:
    pinned = Version(spec)
    if pinned.major == 0 and pinned.minor == 0:
        return v == pinned
    return v >= pinned and _series(v) == _series(pinned)


def admits(pin: Pin, version: str) -> bool:
    if pin.kind == CARGO:
        return _caret_admits(pin.spec, Version(version))
    return SpecifierSet(pin.spec).contains(version, prereleases=True)


def replace_spec(spec: str, replacements: dict[int, str]) -> str:
    """Replace the version token of clause i with replacements[i]; nothing else changes."""
    out: str = spec
    clauses: list[re.Match[str]] = list(_CLAUSE.finditer(spec))
    for index in sorted(replacements, reverse=True):
        token = clauses[index]
        out = out[: token.start(3)] + replacements[index] + out[token.end(3):]
    return out


def _next_cargo(spec: str, v: Version, version: str) -> str | None:
    if _CARGO_VERSION.fullmatch(spec) is None:
        raise PinError(f"unsupported crate requirement {spec!r}")
    pinned = Version(spec)
    if v < pinned:
        raise PinError(f"{version} is lower than the pinned {spec}")
    return None if _caret_admits(spec, v) else version


def _next_python(spec: str, v: Version, version: str) -> str | None:
    if not spec:
        return None  # unpinned: any version is admitted and there is no floor to raise
    clauses: list[re.Match[str]] = list(_CLAUSE.finditer(spec))
    ops: list[str] = [c.group(1) for c in clauses]
    if ops == ["=="]:
        pinned = Version(clauses[0].group(3))
        if v < pinned:
            raise PinError(f"{version} is lower than the pinned == {pinned}")
        return None if v == pinned else replace_spec(spec, {0: version})
    if ">=" not in ops or not set(ops) <= {">=", "<"} or len(ops) != len(set(ops)):
        raise PinError(f"unsupported specifier {spec!r} (only >= with an optional <, or a single ==)")
    floor_index: int = ops.index(">=")
    floor = Version(clauses[floor_index].group(3))
    if v < floor:
        raise PinError(f"{version} is lower than the floor >= {floor}")
    raise_floor: bool = _series(v) > _series(floor)
    if SpecifierSet(spec).contains(v, prereleases=True) and not raise_floor:
        return None
    replacements: dict[int, str] = {floor_index: _floor_text(version)}
    if "<" in ops:
        cap_index: int = ops.index("<")
        if v >= Version(clauses[cap_index].group(3)):
            replacements[cap_index] = _next_series(v)
    return replace_spec(spec, replacements)


def next_spec(pin: Pin, version: str) -> str | None:
    """The pin's specifier rewritten to take `version`, or None when it should stay as is.

    A pin stays when it already admits the version and the version starts no new
    series (a new minor for 0.x, a new major after 1.0). Otherwise the floor moves to
    the version and a cap that excludes it moves to the next series.
    """
    v = Version(version)
    if pin.kind == CARGO:
        return _next_cargo(pin.spec, v, version)
    return _next_python(pin.spec, v, version)
