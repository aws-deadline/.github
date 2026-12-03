# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# The next release version of the release train's weekly check (rt_plan.py, rt_weekly.py): what a repository's own
# "Release: Bump" workflow would compute, without running semantic-release itself. Ported from the train's
# release_notes module; only the git helper and the TOML reader differ.
#
#   next_version()     python-semantic-release's rules for conventional commits, read from the repo's
#                      [tool.semantic_release]: a breaking commit (`type!:` or a BREAKING CHANGE footer)
#                      is major, a type in minor_tags minor, one in patch_tags patch, anything else no
#                      release; major_on_zero = false turns a major into a minor while on 0.x (how
#                      0.13 -> 0.14 happened). Merge commits are ignored, as semantic-release does.
#                      A squash commit is read as semantic-release 10 reads it (parse_squash_commits,
#                      on by default): GitHub's squash message lists the PR's commits as `* type: subject`
#                      paragraphs in the body, and each one that is a conventional header is a commit of its
#                      own (unsquash()).
#   previous_release() the highest X.Y.Z (or vX.Y.Z) release tag reachable from the ref.
#   commits_since()    the commits since that tag, as semantic-release reads them.
from __future__ import annotations

import os
import re
import subprocess
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import tomllib
except ImportError:  # Python 3.10, for local test runs; the workflow runs a newer Python
    import tomli as tomllib  # type: ignore[no-redef, unused-ignore]

from packaging.version import InvalidVersion, Version

__all__ = ["PsrConfig", "Commit", "Parsed", "parse", "parse_all", "unsquash", "bump_level", "next_version",
           "previous_release", "commits_since"]


def git(repo: Path, *args: str, strip: bool = True) -> str:
    env: dict[str, str] = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, check=False,
                          timeout=600)
    if proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {proc.stderr.strip()[-400:]}")
    return proc.stdout.strip() if strip else proc.stdout


# A release tag: X.Y.Z, or vX.Y.Z.
_TAG = re.compile(r"^v?(\d+\.\d+\.\d+)$")
# A conventional commit header: type(scope)!: description
_HEADER = re.compile(r"^(?P<type>[A-Za-z]+)(?:\((?P<scope>[^)\n]+)\))?(?P<bang>!)?: +(?P<descr>\S.*)$")
_BREAKING_FOOTER = re.compile(r"^BREAKING[ -]CHANGE: ", re.MULTILINE)
# semantic-release's defaults for the conventional parser (used when a repo has no config).
_DEFAULT_ALLOWED: tuple[str, ...] = ("build", "chore", "ci", "docs", "feat", "fix", "perf", "style", "refactor",
                                     "test")
_LEVELS: dict[str, int] = {"patch": 1, "minor": 2, "major": 3}


@dataclass(frozen=True)
class PsrConfig:
    """The parts of [tool.semantic_release] that decide the next version."""

    major_on_zero: bool = True
    allowed_tags: tuple[str, ...] = _DEFAULT_ALLOWED
    minor_tags: tuple[str, ...] = ("feat",)
    patch_tags: tuple[str, ...] = ("fix", "perf")

    @classmethod
    def from_pyproject(cls, text: str) -> PsrConfig:
        doc: dict[str, Any] = tomllib.loads(text)
        psr: dict[str, Any] = doc.get("tool", {}).get("semantic_release", {})
        parser: dict[str, Any] = psr.get("commit_parser_options", {})
        default: PsrConfig = cls()
        return cls(major_on_zero=bool(psr.get("major_on_zero", default.major_on_zero)),
                   allowed_tags=tuple(parser.get("allowed_tags", default.allowed_tags)),
                   minor_tags=tuple(parser.get("minor_tags", default.minor_tags)),
                   patch_tags=tuple(parser.get("patch_tags", default.patch_tags)))


@dataclass(frozen=True)
class Commit:
    sha: str
    message: str
    parents: int = 1


@dataclass(frozen=True)
class Parsed:
    commit: Commit
    type: str
    scope: str
    descr: str
    breaking: bool


def parse(commit: Commit, config: PsrConfig) -> Parsed | None:
    """The conventional-commit reading of one commit, or None (a merge, a non-conventional or a disallowed type)."""
    if commit.parents > 1:
        return None
    lines: list[str] = commit.message.strip().splitlines()
    match = _HEADER.match(lines[0].strip()) if lines else None
    if match is None or match.group("type") not in config.allowed_tags:
        return None
    body: str = "\n".join(lines[1:])
    return Parsed(commit, match.group("type"), match.group("scope") or "", match.group("descr").strip(),
                  bool(match.group("bang")) or bool(_BREAKING_FOOTER.search(body)))


# semantic-release's squash filters (ConventionalCommitParser.filters): git's own squash headers vanish, and a
# bulleted or indented conventional header moves to the start of its paragraph.
_SQUASH_DROP: tuple[re.Pattern[str], ...] = (
    re.compile(r"^[\t ]*commit [0-9a-f]+$\n?", re.MULTILINE),
    re.compile(r"^[\t ]*Author: .+$\n?", re.MULTILINE),
    re.compile(r"^[\t ]*Date: .+$\n?", re.MULTILINE),
    re.compile(r"^[\t ]*Squashed commit of the following:.*$\n?", re.MULTILINE),
)
_GIT_HEADER_COMMIT = re.compile(r"^[\t ]*commit [0-9a-f]+$", re.MULTILINE)


def unsquash(message: str, config: PsrConfig) -> list[str]:
    """The commit messages semantic-release finds in one message (_find_squashed_commits_in_str).

    A paragraph that is a conventional header whose subject has more than one word starts a new commit;
    any other paragraph belongs to the commit before it. The first paragraph always starts one.
    """
    types: str = "|".join(re.escape(t) for t in config.allowed_tags)
    prefix = re.compile(rf"^(?:[\t ]*[*-][\t ]+|[\t ]+)?({types})\b", re.MULTILINE)
    subject = re.compile(rf"^(?:{types})(?:\((?P<scope>[^\n]+)\))?(?P<bang>!)?:\s+(?P<subject>[^\n]+)")
    found: list[str] = []
    for chunk in _GIT_HEADER_COMMIT.split(message.replace("\r", "").strip()):
        separate: list[str] = []
        current: str = ""
        for paragraph in filter(None, chunk.strip().split("\n\n")):
            clean: str = paragraph
            for pattern in _SQUASH_DROP:
                clean = pattern.sub("", clean)
            clean = prefix.sub(r"\1", clean)
            if not clean.strip():
                continue
            match = subject.search(clean)
            if match is not None and len(match.group("subject").split(" ")) > 1:
                if current:
                    separate.append(current)
                current = clean
                continue
            if not separate and not current:
                current = textwrap.dedent(clean)
                continue
            if current:
                current += f"\n\n{textwrap.dedent(clean)}"
        found += [*separate, current]
    return [m for m in found if m] or [message]


def parse_all(commit: Commit, config: PsrConfig) -> list[Parsed]:
    """Every conventional commit semantic-release reads in one commit: one, or several for a squash commit."""
    if commit.parents > 1:
        return []
    out: list[Parsed] = []
    for message in unsquash(commit.message, config):
        parsed: Parsed | None = parse(Commit(commit.sha, message, commit.parents), config)
        if parsed is not None:
            out.append(parsed)
    return out


def _level(parsed: Parsed, config: PsrConfig) -> str | None:
    if parsed.breaking:
        return "major"
    if parsed.type in config.minor_tags:
        return "minor"
    if parsed.type in config.patch_tags:
        return "patch"
    return None


def bump_level(previous: str, commits: list[Commit], config: PsrConfig) -> str | None:
    """major / minor / patch / None for the commits since `previous`."""
    levels: list[str] = [lvl for c in commits for p in parse_all(c, config)
                         if (lvl := _level(p, config)) is not None]
    if not levels:
        return None
    level: str = max(levels, key=lambda lvl: _LEVELS[lvl])
    if level == "major" and not config.major_on_zero and Version(previous).major == 0:
        return "minor"
    return level


def next_version(previous: str, commits: list[Commit], config: PsrConfig) -> str | None:
    level: str | None = bump_level(previous, commits, config)
    if level is None:
        return None
    v: Version = Version(previous)
    if level == "major":
        return f"{v.major + 1}.0.0"
    if level == "minor":
        return f"{v.major}.{v.minor + 1}.0"
    return f"{v.major}.{v.minor}.{v.micro + 1}"


def previous_release(repo: Path, ref: str) -> tuple[str, str]:
    """(version, tag) of the highest release tag (`X.Y.Z` or `vX.Y.Z`) reachable from ref."""
    best: tuple[Version, str] | None = None
    for tag in git(repo, "tag", "--merged", ref).split():
        match = _TAG.fullmatch(tag)
        if match is None:
            continue
        try:
            version: Version = Version(match.group(1))
        except InvalidVersion:
            continue
        # On a tie (0.15.0 and an older v0.15.0 on one commit) either names the same release.
        if best is None or version > best[0]:
            best = (version, tag)
    if best is None:
        raise ValueError(f"no release tag is reachable from {ref}")
    return str(best[0]), best[1]


def commits_since(repo: Path, tag: str, ref: str) -> list[Commit]:
    """The commits in tag..ref, newest first, as semantic-release reads them."""
    out: str = git(repo, "log", "--format=%H%x1f%P%x1f%B%x1e", f"refs/tags/{tag}..{ref}")
    commits: list[Commit] = []
    for record in filter(None, (r.strip("\n") for r in out.split("\x1e"))):
        sha, parents, message = (record.split("\x1f", 2) + ["", ""])[:3]
        commits.append(Commit(sha.strip(), message, len(parents.split())))
    return commits
